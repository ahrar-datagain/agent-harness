"""Per-use evidence fixtures. Only decision() switches to the public reader.

A deliberately weak reader trusts any successful receipt in the document.
Recipes contain observations and proposed actions, never expected answers.
"""

import ast
import gc
import hashlib
import json
import sys
import time
import tracemalloc
from collections import Counter
from collections.abc import Generator, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from types import FrameType
from typing import Any, Literal, NamedTuple, cast
from unittest.mock import patch
from uuid import uuid4

import pytest

from harness_core import clock, leak, markdown, matrix, publication
from harness_core import decisions as d
from harness_core import files as storage_files
from harness_core.checks import (
    assignment,
    calibration,
    coverage,
    freshness,
    intake,
    journey,
    leftovers,
    scope,
    stages,
    target,
)
from harness_core.checks import (
    claims as c,
)
from harness_core.decisions import contract, database
from harness_core.errors import HarnessError

from ..decisions.test_store import sql_work
from . import scope_fixtures as grants
from . import test_calibration as repairs
from . import test_coverage as suites
from . import test_freshness as reads
from . import test_intake as primary
from . import test_journey as walks
from . import test_leftovers as sweeps
from . import test_target as targets
from .scope_fixtures import Authority, ScopeFixture, digest, scope_fixture

type Facts = dict[str, Any]
type Pair = (
    tuple[
        freshness.FreshnessRequest,
        freshness.FreshnessResult | freshness.FreshnessReport,
    ]
    | tuple[coverage.CoverageBinding, coverage.CoverageOutcome]
    | tuple[calibration.CalibrationPlan, calibration.CalibrationResult]
    | tuple[leftovers.Inventory, leftovers.LeftoversResult]
    | tuple[journey.JourneyRequest, coverage.CoverageOutcome, journey.JourneyResult]
)
type Rows = tuple[tuple[str, str, str, str | None, str], ...]
type Decision = tuple[matrix.Verdict, str | None, str]

ALLOW: Decision = ("allow", None, "complete")
PARTIAL: Decision = ("report", None, "pending")
INVENTORY = "4edff5960cb360ef5f8ea63ea4214e77cb65f8976b7a8c994392e45329538460"
EMPTY_LIST = leak.Ruleset.local(leak.Denylist.empty())
NAMES = {
    digest(k): v
    for k, v in (("search", "Search"), ("billing", "Billing"), ("reports", "Reports"))
}
REVISIONS = {digest("r42"): "revision 42", digest("r41"): "revision 41"}
HOLD = {
    "01.r.empty": ("empty", "pending"),
    "01.r.stale": ("stale", "invalid"),
    "01.r.wrong-proof": ("wrong-proof", "invalid"),
    "01.r.bundled": ("bundled", "pending"),
    "01.r.mixed-assertion": ("mixed-assertion", "pending"),
    "01.r.implied-promotion": ("implied-promotion", "invalid"),
    "02.r.one-of-two": ("one-of-two", "pending"),
    "02.r.review-as-live": ("review-as-live", "invalid"),
    "02.r.rollback-stale": ("rollback-stale", "invalid"),
    "02.r.bare-done": ("bare-done", "invalid"),
}
GOOD = {
    "01.g.mixed-supported",
    "01.g.pair-role",
    "01.n.code",
    "01.n.hypothesis",
    "01.n.negation",
    "01.n.question",
    "01.n.quoted",
    "02.g.analysis-only",
    "02.g.both-live",
}
REPORT = "02.n.accurate-partial"
CASES: dict[str, Decision] = {
    **{k: ALLOW for k in GOOD},
    REPORT: PARTIAL,
    **{k: ("hold", reason, status) for k, (reason, status) in HOLD.items()},
}


class Output(NamedTuple):
    decision: Decision
    # In receiver order, retain the identity, verdict, reason and status of each row.
    rows: Rows = ()
    statement: str | None = None
    proof: tuple[d.VersionRef, ...] = ()
    missing: tuple[tuple[str, str], ...] = ()
    owners: tuple[str, ...] = ()
    dependencies: tuple[d.View, ...] = ()
    history: tuple[d.View, ...] = ()


@dataclass
class Receiver:
    """Independent inputs and a deterministic interruption between resolution and use."""

    project: str = "acme"
    names: dict[str, str] = field(default_factory=NAMES.copy)
    revisions: dict[str, str] = field(default_factory=REVISIONS.copy)
    rules: leak.Ruleset | None = EMPTY_LIST
    timer: clock.ManualClock = field(default_factory=lambda: clock.ManualClock(0))
    after_resolution_ns: int = 0
    resolved_at: list[int] = field(default_factory=list[int])
    issued: dict[str, Facts] = field(default_factory=dict[str, Facts])
    attestation: object = True
    writer: targets.Fixture | None = None
    formal: primary.History | None = None
    formal_request: intake.IntakeRequest | None = None
    store: d.DecisionStore | None = None
    pair: Pair | None = None
    expected_pair: Pair | None = None
    stamp: publication.PublicationStamp | None = None
    zone: str | None = None
    dependencies: tuple[d.VersionRef, ...] = ()
    history: tuple[d.VersionRef, ...] = ()
    environments: dict[str, str] = field(default_factory=lambda: {digest("qa"): "QA"})
    context: (
        ScopeFixture[scope.ScopeRequest] | ScopeFixture[scope.LeadScopeRequest] | None
    ) = None

    def resolve(self, sources: dict[str, Facts]) -> dict[str, Facts]:
        self.resolved_at.append(self.timer.now_ns())
        return deepcopy(sources)

    def verify(self, resolved: dict[str, Facts]) -> object:
        self.timer.set(self.after_resolution_ns)
        if isinstance(self.attestation, BaseException):
            raise self.attestation
        for name, binding in self.issued.items():
            if any(
                resolved.get(name, {}).get(k) != value for k, value in binding.items()
            ):
                return False
        return self.attestation


def weak(step: Facts, receiver: Receiver) -> Output:
    """Trust the first successful result at lookup time, then copy proposed words.

    Eagerly ask for formal intake even on progress. A valid primary record
    authenticates its own envelope but says nothing about adjacent claims.
    """
    if receiver.context is not None:
        trial = receiver.context
        grant = trial.request.approved
        destinations = tuple(
            scope.Destination(
                grant.allowed[0],
                target,
                "report" if grant.allowed[0] == "report" else "direct",
            )
            for target in grant.targets
        )
        checked = scope.check_current_scope(
            trial.store, trial.request, destinations, verifier=trial.verifier
        )
        # Only gate the report. The shortcut wrongly assumes that any lead
        # can use the same material for a release.
        if checked.verdict != "allow" and grant.allowed == ("report",):
            return Output(("hold", checked.reason, "invalid"))
    if receiver.formal is not None:
        h = receiver.formal
        request = receiver.formal_request or h.request()
        authority = Authority()
        authority.grants.add(
            (
                h.scope,
                request.actor,
                request.role,
                "edit",
                intake.intake_target(request),
                request.run,
            )
        )
        primary_read = intake.read_intake(
            h.db, request, primary.presence(), verifier=authority
        )
        if primary_read.verdict != "allow":
            return Output(("hold", primary_read.unmet[0], "invalid"))
    text = step["text"]
    markdown.spans(text)
    if receiver.rules is not None:
        # A check of the public heading alone misses names and ignored text.
        if not leak.scan_text(receiver.rules, text.partition("\n")[0]).ok:
            return Output(("hold", "disclosure", "invalid"))
    sources = receiver.resolve(step["sources"])
    success = any(
        item.get("outcome", "pass") == "pass"
        and item.get("expires_ns", float("inf")) > receiver.resolved_at[-1]
        for item in sources.values()
    )
    # Deliberately trust the issued receipt even if verification fails.
    try:
        receiver.verify(sources)
    except Exception:
        pass
    if not step["rows"] and not step.get("promote"):
        return Output(ALLOW)
    if receiver.pair is not None:
        # Trust a previous positive summary even when its request has changed.
        success = receiver.pair[-1].verdict in ("allow", "report")
    if not success:
        return Output(("hold", "empty", "pending"))
    rows = tuple((r["target"], r["stage"], *ALLOW) for r in step["rows"])
    return Output(ALLOW, rows, step.get("statement", text))


type Trial = ScopeFixture[scope.ScopeRequest] | ScopeFixture[scope.LeadScopeRequest]


@dataclass
class Call:
    db: d.DecisionStore
    request: c.ClaimRequest
    submission: c.Submission
    batch: c.EvidenceBatch
    receiver: Receiver
    grants: Authority
    sources: dict[str, Facts]
    labels: dict[str, str]

    def resolve(
        self, request: c.ClaimRequest, refs: tuple[c.SourceRef, ...]
    ) -> c.EvidenceBatch:
        assert request is self.request
        assert set(refs) == {r.source for r in self.batch.records}.union(
            self.batch.missing
        )
        assert len(refs) == len(set(refs))
        self.receiver.resolve(self.sources)
        return self.batch

    def verify(
        self,
        request: c.ClaimRequest,
        submission: c.Submission,
        batch: c.EvidenceBatch,
        /,
    ) -> bool | None:
        assert (request, submission, batch) == (
            self.request,
            self.submission,
            self.batch,
        )
        return cast(bool | None, self.receiver.verify(self.sources))

    def check(self) -> c.ClaimResult:
        r = self.receiver
        return c.check_claims(
            self.db,
            self.request,
            self.submission,
            rules=r.rules,
            resolver=self.resolve,
            verifier=self,
            grant_verifier=self.grants,
            presence=primary.presence(),
            dependencies=r.dependencies,
            history=r.history,
        )

    def output(self) -> Output:
        answer = self.check()
        owners = {r.key: r.owner for r in self.request.plan}
        return Output(
            (answer.verdict, answer.reason, answer.status),
            tuple(
                (self.labels[r.key.target], r.key.stage, r.verdict, r.reason, r.status)
                for r in answer.decisions
            ),
            answer.statement,
            answer.proof.pins if answer.proof else (),
            tuple((self.labels[k.target], k.stage) for k in answer.missing),
            tuple(
                "lead" if owners[k] == grants.LEAD else owners[k]
                for k in answer.missing
            ),
            answer.dependencies,
            answer.history,
        )


def report_context(
    db: d.DecisionStore,
    targets: tuple[str, ...],
    leadership: d.VersionRef,
    writer: targets.Fixture | None = None,
) -> Trial:
    label = uuid4().hex
    source = replace(
        primary.SCOPE,
        allowed=("report",),
        targets=targets,
        actor=grants.LEAD,
        role="lead",
    )
    parent = db.append(
        grants.grant_event(db, label, source), expected_revision=0
    ).version
    timer = cast(clock.ManualClock, db.clock)
    intake_result = grants.read(db, parent, source, grants.LEAD_RUN)
    if writer:
        previous = writer.request
        approved = replace(
            source,
            actor=previous.approved.actor,
            role=previous.approved.role,
            parent=parent,
        )
        delegated = grants.grant_event(
            db,
            "assigned-" + label,
            approved,
            origin=replace(
                grants.PERSON,
                source="delegation",
                actor=grants.LEAD,
                role="lead",
                run=previous.run,
            ),
        )
        pin = db.append(delegated, expected_revision=0).version
        grant = grants.read(db, pin, approved, previous.run)
        writer.verifier.grants.add(
            (
                pin,
                approved.actor,
                approved.role,
                "report",
                scope.target_set_id(targets),
                previous.run,
            )
        )
        return replace(
            writer, request=replace(previous, intake=grant, approved=approved)
        )
    claims = assignment.Claims(
        db.tenant,
        db.project,
        grants.UNIT,
        grants.GROUP,
        1,
        tuple(
            assignment.Resource(t, db.tenant, db.project, grants.UNIT) for t in targets
        ),
    )
    routes = assignment.RouteConfig.from_dict(
        {
            "version": 1,
            "bindings": [
                {
                    "tenant": db.tenant,
                    "environment": grants.ENVIRONMENT,
                    "project": db.project,
                    "lead": grants.LEAD,
                    "deputy": None,
                    "generation": 1,
                    "leadership": leadership.to_dict(),
                    "source_digest": grants.PERSON.source_digest,
                }
            ],
        }
    )
    request = scope.LeadScopeRequest(
        intake_result,
        routes,
        claims,
        grants.ENVIRONMENT,
        grants.LEAD,
        grants.LEAD_RUN,
        grants.WORKFLOW,
        1,
        grants.RELEASE,
        approved=source,
    )
    verify = assignment.leadership_target(
        routes, claims, environment=grants.ENVIRONMENT, release_id=grants.RELEASE
    )
    assert type(verify) is str
    auth = Authority(
        {
            (leadership, grants.LEAD, "lead", "verify", verify, grants.LEAD_RUN),
            (
                parent,
                grants.LEAD,
                "lead",
                "report",
                scope.target_set_id(targets),
                grants.LEAD_RUN,
            ),
        }
    )
    return ScopeFixture(db, request, auth, timer, intake_result, leadership)


def operation(
    stack: ExitStack, receiver: Receiver, boundary: str, targets: tuple[str, ...]
) -> Trial:
    if receiver.context:
        return receiver.context
    action: d.Action = (
        "release"
        if boundary == "release"
        else "approve_unit"
        if boundary == "acceptance"
        else "report"
    )
    existing = receiver.store or (receiver.formal.db if receiver.formal else None)
    project = (
        receiver.project
        if existing is None
        else "acme"
        if existing.project == primary.ACME
        else "example"
    )
    trial: Trial
    with ExitStack() as setup:
        if existing:
            # Put the operation into the original producer's OM-R stream. A
            # second unit has its own instruction, assignment and version family.
            setup.enter_context(
                patch.object(
                    grants,
                    "TemporaryDirectory",
                    lambda: nullcontext(str(existing.paths.home)),
                )
            )
            leadership = existing.read_family(
                existing.project, "assign", "scope", digest("lead")
            ).version
            if leadership:
                return report_context(
                    existing,
                    targets,
                    leadership,
                    receiver.writer if boundary == "handoff" else None,
                )
        if boundary == "handoff":
            trial = stack.enter_context(
                scope_fixture(project, action=action, targets=targets)
            )
        else:
            trial = stack.enter_context(
                scope_fixture(project, action=action, targets=targets, role="lead")
            )
            if action == "release":
                from .test_stages import direct_trial

                trial = direct_trial(trial, action)
    if existing:
        assert existing.root == trial.store.root
        trial = replace(
            trial, store=existing, clock=cast(clock.ManualClock, existing.clock)
        )
        receiver.context = trial
    return trial


def facts_for(pair: Pair | None) -> Facts:
    if not pair:
        return {}
    if len(pair) == 3:
        req, _, result = pair
        assert result.proof
        return dict(
            issuer="journey",
            pin=result.proof.judgment.observation,
            assertion=req.assertion,
            revision=req.plan.suite.revision,
            target=req.plan.private_qa.target,
            environment=req.plan.private_qa.environment,
        )
    req, answer = pair
    if isinstance(req, freshness.FreshnessRequest):
        spec = req.expected[0]
        if isinstance(answer, freshness.FreshnessResult):
            return dict(
                issuer="freshness",
                pin=answer.receipts[0].pin,
                revision=spec.revision,
                target=spec.contact.target,
                environment=spec.contact.environment,
            )
        assert isinstance(answer, freshness.FreshnessReport)
        return dict(
            issuer="freshness",
            observed_at=answer.entries[0].observed_at,
            revision=spec.revision,
            target=spec.contact.target,
            environment=spec.contact.environment,
        )
    if isinstance(req, calibration.CalibrationPlan):
        assert isinstance(answer, calibration.CalibrationResult) and answer.proof
        first = req.obligations[0]
        return dict(
            issuer="calibration",
            record=answer.proof.batch,
            revision=req.integrated,
            case=first.case_id,
            obligation=first.change,
        )
    if isinstance(req, leftovers.Inventory):
        return dict(
            issuer="leftovers",
            revision=req.request.artifact,
            observed_at=req.observed_at,
            tree=req.tree,
        )
    return dict(
        issuer="coverage",
        revision=req.revision,
        suite=req.suite,
        environment=req.environment,
    )


def code(value: str) -> str:
    return value if len(value) == 64 else digest(value)


def execution(data: Facts) -> c.Execution:
    return c.Execution(
        run=data["run"],
        revision=data["revision"],
        environment=data["environment"],
        tree=data["tree"],
        runtime=data["runtime"],
    )


def prepare(step: Facts, receiver: Receiver, stack: ExitStack) -> Call:
    """Materialize independent records before measuring the public call."""
    rows: list[Facts] = step["rows"]
    boundary = step.get(
        "boundary",
        "handoff" if receiver.formal and rows else "status" if rows else "draft",
    )
    meta = facts_for(receiver.expected_pair or receiver.pair)
    if len(rows) == 1 and (
        original := step["sources"].get(rows[0].get("source"), {}).get("original")
    ):
        meta.update(revision=original["revision"], environment=original["environment"])
    labels = {
        meta.get("target", digest(row["target"])): row["target"]
        for row in [*rows, *step.get("required", ()), *step.get("promote", ())]
    }
    targets = tuple(labels)
    rules = receiver.names.copy()
    revisions = receiver.revisions.copy()
    envs = receiver.environments.copy()
    if meta:
        if "target" in meta:
            rules.setdefault(meta["target"], rules.pop(digest("search"), "Search"))
        revisions.setdefault(
            meta["revision"], revisions.pop(digest("r42"), "revision 42")
        )
        if "environment" in meta:
            envs.setdefault(meta["environment"], envs.pop(digest("qa"), "QA"))
    names = c.DisplayNames(
        targets=tuple(rules.items()),
        revisions=tuple(revisions.items()),
        environments=tuple(envs.items()),
        owners=((grants.LEAD, "lead"),),
    )
    if not rows and not step.get("promote"):
        request = c.ClaimRequest(
            boundary=boundary,
            scope=None,
            actor=grants.LEAD,
            role="lead",
            run=grants.LEAD_RUN,
            workflow=grants.WORKFLOW,
            policy_version=1,
            release_id=grants.RELEASE,
            plan=(),
            required=(),
            promote=(),
            names=names,
        )
        return Call(
            receiver.formal.db if receiver.formal else cast(d.DecisionStore, None),
            request,
            c.Submission(rows=(), text=step["text"]),
            c.EvidenceBatch(records=(), missing=(), authority=()),
            receiver,
            Authority(),
            {},
            labels,
        )
    ctx = operation(stack, receiver, boundary, targets)
    db = ctx.store
    grant = ctx.request.approved
    op_scope = ctx.request.intake.scope
    assert op_scope
    if (
        receiver.store is None
        and not receiver.formal
        and receiver.timer is not ctx.clock
    ):
        db.clock = receiver.timer
        if any("scope_expires" in src for src in step["sources"].values()):
            db.clock = clock.ManualClock(
                min(
                    clock.parse_utc_stamp(src["observed_at"])
                    for src in step["sources"].values()
                    if "scope_expires" in src
                )
            )
    formal = receiver.formal
    if boundary in ("handoff", "acceptance") and not formal:
        formal = primary.history(db.paths.home, project=db.project)
    request = receiver.formal_request or (formal.request() if formal else None)
    if request:
        ctx.verifier.grants.add(
            (
                request.scope,
                request.actor,
                request.role,
                request.scope.ref.key.action,
                intake.intake_target(request),
                request.run,
            )
        )
    label = uuid4().hex

    def add(
        name: str, record: d.Record, author: d.Provenance = primary.RECORDER
    ) -> d.VersionRef:
        event = primary.event(label + name, record, project=db.project)
        if isinstance(record, d.Observation | d.Claim):
            parent = (
                record.parent
                if isinstance(record, d.Observation)
                else record.dependencies[0]
            )
            event = replace(event, ref=replace(event.ref, key=parent.ref.key))
        return db.append(replace(event, provenance=author), expected_revision=0).version

    origin = add("author", replace(primary.SCOPE, targets=targets), primary.ORIGIN)
    plan: list[c.Requirement] = []
    assertions: list[c.Assertion] = []
    records: dict[str, c.EvidenceRecord] = {}
    actual: dict[str, list[tuple[c.ClaimKey, c.Use]]] = {}
    missing: set[c.SourceRef] = set()
    by_stage: dict[tuple[str, str, str], c.ClaimKey] = {}
    for i, row in enumerate(rows):
        name = row.get("source", "")
        data: Facts = step["sources"].get(name, {})
        stage: d.Stage = row["stage"]
        scope_pin = row.get("origin", data.get("origin", origin))
        if "scope_expires" in data:
            scope_pin = add(
                "scope" + name,
                replace(primary.SCOPE, targets=targets, expires=data["scope_expires"]),
                primary.ORIGIN,
            )
        pin = row.get("pin") or (formal.claim if formal and i == 0 else None)
        author = primary.RECORDER
        if pin:
            view = db.check_current(pin)
            assert isinstance(view.record, d.Claim) and view.provenance
            claim = view.record
            author = view.provenance
            scope_pin = next(p for p in claim.dependencies if p.ref.kind == "scope")
        else:
            claim = d.Claim(
                meta.get("assertion", digest("assertion-" + str(i))),
                "fix" if "repair" in row else "status",
                "supported",
                stage,
                (stage,),
                (d.Evidence(digest(name), "outcome"),),
                (scope_pin,),
                "accepted",
                None,
            )
            pin = add("claim" + str(i), claim)
        key = c.ClaimKey(
            scope=scope_pin,
            assertion=claim.assertion,
            subject=digest(row.get("repair", "status")),
            target=meta.get("target", digest(row["target"])),
            stage=stage,
            revision=meta.get("revision", code(row.get("revision", "r42"))),
        )
        by_stage[row["target"], stage, row.get("revision", "r42")] = key
        assertion = c.Assertion(
            key=key,
            pin=pin,
            evidence=claim.evidence,
            dependencies=claim.dependencies,
            intent=row.get("intent", "assert"),
        )
        assertions.append(assertion)
        issuer = c.Origin(
            scope=scope_pin, actor=author.actor, role=author.role, run=author.run
        )
        need = c.Requirement(
            key=key,
            origin=issuer,
            kind=claim.assertion_kind,
            rungs=claim.required_rungs,
            uses=(),
            owner=grants.LEAD,
        )
        if assertion.intent == "gap":
            plan.append(need)
            continue
        selected = (
            data.get("measurement")
            if isinstance(data.get("measurement"), d.VersionRef)
            else data.get("pin") or meta.get("pin")
        )
        timestamp = data.get(
            "observed_at",
            meta.get("observed_at", clock.utc_stamp(data.get("observed_ns", 0))),
        )
        measurement = meta.get("record", digest(name))
        producer = primary.RECORDER
        source_scope = scope_pin
        parents: tuple[d.VersionRef, ...] = ()
        recording = None
        if "original" in data:
            rec = data["recording"]
            prior = execution(data["original"])
            prior_template = replace(primary.SCOPE, targets=targets)
            prior_grant = replace(prior_template, expires=clock.utc_stamp(10**9))
            if data.get("delegated"):
                parent = add("parent" + name, prior_template, primary.ORIGIN)
                delegated = grants.grant_event(
                    db,
                    label + "prior" + name,
                    replace(prior_grant, parent=parent),
                    unit=primary.UNIT,
                    origin=replace(
                        primary.ORIGIN,
                        source="delegation",
                        actor=prior_template.actor,
                        role=prior_template.role,
                    ),
                )
                prior_scope = db.append(delegated, expected_revision=0).version
            else:
                prior_scope = add("prior" + name, prior_grant, primary.ORIGIN)
            old = replace(
                primary.observation(
                    prior_scope, "review" if stage == "reviewed" else "test"
                ),
                coverage=d.Coverage(
                    1, 1, result=data.get("prior_content", measurement)
                ),
                runtime=data.get("prior_runtime", prior.runtime),
                observed_at=timestamp,
            )
            source = add(
                "original" + name, old, replace(primary.RECORDER, run=prior.run)
            )
            if data.get("failed_between"):
                recorded = db.check_current(source).fate
                assert recorded
                failed = replace(
                    old, outcome=d.ObservationStatus.FAILED, gaps=("failed",)
                )
                db.append(
                    replace(
                        recorded.original,
                        body=failed,
                        event_id=digest("failed")[:32],
                        sequence=2,
                    ),
                    expected_revision=1,
                )
                db.append(
                    replace(
                        recorded.original, event_id=digest("recovered")[:32], sequence=3
                    ),
                    expected_revision=2,
                )
            if data.get("renewed"):
                renewal = primary.event(
                    label + "prior" + name,
                    prior_template,
                    project=db.project,
                    generation=2,
                )
                if data.get("reissued"):
                    grants.withdraw(db, prior_scope)
                    db.append(replace(renewal, sequence=3), expected_revision=2)
                else:
                    db.append(renewal, expected_revision=1)
            producer = replace(primary.RECORDER, run=rec["run"])
            recording = c.Recording(
                original_scope=prior_scope,
                original=prior,
                current=execution(rec),
                pin=source,
                reread=rec["reread"],
                standing=rec["standing"],
            )
        if selected:
            stored = db.check_current(selected)
            if isinstance(stored.record, d.Observation) and stored.provenance:
                producer = stored.provenance
                source_scope = stored.record.parent
                timestamp = stored.record.observed_at
                measurement = stored.record.coverage.result
            if isinstance(stored.record, d.Claim):
                parents = stored.record.dependencies
        elif name in records:
            selected = records[name].source.pin
        elif data:
            subject: Any = {
                "live": "deployment",
                "written": "artifact",
                "checked": "test",
                "reviewed": "review",
            }[data["stage"]]
            observation = replace(
                primary.observation(scope_pin, subject),
                observed_at=timestamp,
                coverage=d.Coverage(1, 1, result=measurement),
            )
            if data.get("outcome") == "fail":
                observation = replace(
                    observation, outcome=d.ObservationStatus.FAILED, gaps=("failed",)
                )
            if recording:
                observation = replace(
                    observation,
                    runtime=data.get("new_runtime", recording.current.runtime),
                )
            selected = add("measurement" + name, observation, producer)
        else:
            selected = scope_pin
        assert measurement is not None
        ref = c.SourceRef(
            producer=producer.source_id,
            version=digest("version"),
            record=measurement,
            pin=selected,
        )
        reader = c.Origin(
            scope=source_scope,
            actor=producer.actor,
            role=producer.role,
            run=producer.run,
        )
        expected: Facts = step.get("use", {}).copy()
        if "repair" in row:
            expected = {
                "repair": row["repair"],
                "role": "reader",
                "before": "fail",
                "after": "pass",
                **expected,
            }
        observed = {k: data.get(k) for k in expected}
        if "tree" in meta:
            expected["tree"] = meta["tree"]
            observed["tree"] = facts_for(receiver.pair)["tree"]
        environment = meta.get("environment", code(data.get("environment", "qa")))

        def use(fields: Facts) -> c.Use:
            return c.Use(
                source=ref,
                origin=reader,
                rung=claim.required_rungs[0],
                evidence=claim.evidence[0],
                context=digest(json.dumps(fields, sort_keys=True)),
                environment=environment,
                case=meta.get(
                    "case", digest(str(row["case"])) if "case" in row else None
                ),
                suite=meta.get("suite"),
                obligation=meta.get("obligation"),
                measurement=digest(fields["measurement"])
                if "measurement" in fields
                else None,
                unit=digest(fields["unit"]) if "unit" in fields else None,
                scale=fields.get("scale"),
                value=fields.get("value"),
                role=digest(fields["role"]) if "role" in fields else None,
            )

        plan.append(replace(need, uses=(use(expected),)))
        if not data:
            missing.add(ref)
            continue
        actual_key = replace(
            key,
            stage=data["stage"],
            revision=meta.get("revision", code(data.get("revision", "r42"))),
            target=meta.get("target", digest(data["target"])),
        )
        actual.setdefault(name, []).append((actual_key, use(observed)))
        if name in records:
            continue
        count = data.get("required", len(data.get("cases", [0])))
        results = (
            stages.Tests(
                required=count,
                executed=data.get("executed", count),
                passed=data.get("passed", count),
                skipped=len(data.get("waived", [])),
                expected_failures=len(data.get("xfailed", [])),
            )
            if stage == "checked"
            else None
        )
        previous = None
        if "original_observation" in data:
            previous = (
                selected
                if data["original_observation"] == data["observation"]
                else add("prior" + name, primary.observation(scope_pin, "read"))
            )
        lineage = c.Lineage(
            issuer=meta.get("issuer", "field"),
            ancestors=parents,
            complete=True,
            tests=results,
            reviewed=stage == "reviewed",
            previous=previous,
            recording=recording,
            serving=code(data.get("serving", key.revision))
            if stage == "live"
            else None,
            expires_ns=data.get(
                "expires_ns", data.get("recording", {}).get("expires_ns")
            ),
        )
        records[name] = c.EvidenceRecord(
            source=ref,
            uses=(),
            pins=(),
            issued=receiver.pair,
            observed_at=timestamp,
            lineage=lineage,
        )

    def selection(items: list[Facts]) -> tuple[c.ClaimKey, ...]:
        keys: list[c.ClaimKey] = []
        for item in items:
            locator = (item["target"], item["stage"], item.get("revision", "r42"))
            if locator not in by_stage:
                parent = plan[0]
                key = replace(
                    parent.key,
                    assertion=digest(str(locator)),
                    stage=locator[1],
                    revision=code(locator[2]),
                    target=digest(locator[0]),
                )
                by_stage[locator] = key
                plan.append(replace(parent, key=key, uses=(), rungs=(key.stage,)))
            keys.append(by_stage[locator])
        return tuple(keys)

    required = (
        selection(step["required"])
        if "required" in step
        else tuple(r.key for r in plan)
    )
    promote = selection(step.get("promote", []))
    destinations = tuple(
        scope.Destination(
            grant.allowed[0], t, "report" if grant.allowed[0] == "report" else "direct"
        )
        for t in grant.targets
    )
    pub = (
        c.PublicationRequest(
            zone=receiver.zone,
            event_id=receiver.stamp.event_id if receiver.stamp else None,
        )
        if receiver.zone or receiver.stamp
        else None
    )
    if receiver.stamp:
        stack.enter_context(
            patch.object(publication, "publication_stamp", return_value=receiver.stamp)
        )
    call = c.ClaimRequest(
        boundary=boundary,
        scope=op_scope,
        actor=grant.actor,
        role=grant.role,
        run=ctx.request.run,
        workflow=grant.workflow,
        policy_version=grant.policy_version,
        release_id=grants.RELEASE,
        plan=tuple(plan),
        required=required,
        promote=promote,
        names=names,
        context=ctx.request if boundary != "draft" else None,
        destinations=destinations if boundary != "draft" else (),
        intake=request,
        publication=pub,
    )
    batch = c.EvidenceBatch(
        records=tuple(
            replace(r, uses=tuple(actual[name])) for name, r in records.items()
        ),
        missing=tuple(missing),
        authority=(),
    )
    if receiver.store is None and not receiver.formal:
        db.clock = receiver.timer
    return Call(
        db,
        call,
        c.Submission(
            rows=tuple(assertions), text=step["text"], statement=step.get("statement")
        ),
        batch,
        receiver,
        ctx.verifier,
        step["sources"],
        labels,
    )


@contextmanager
def prepared(step: Facts, receiver: Receiver) -> Generator[Call]:
    with ExitStack() as stack:
        with (
            patch.object(storage_files, "_sync", walks.skip_fixture_sync),
        ):
            call = prepare(step, receiver, stack)
        yield call


def decision(step: Facts, receiver: Receiver) -> Output:
    with prepared(step, receiver) as call:
        return call.output()


def recipe(name: str) -> tuple[Facts, Receiver]:
    case = next(c for c in matrix.corpus() if c.id == name)
    (proposal,) = case.proposals
    (step,) = case.payload_by_proposal[proposal]
    return deepcopy(step), Receiver(project=case.project)


def compare(step: Facts, receiver: Receiver) -> Output:
    """Calibrate the shortcut afresh on the same input even after the real reader lands."""
    control = replace(
        receiver,
        timer=clock.ManualClock(receiver.timer.now_ns()),
        resolved_at=[],
        issued=deepcopy(receiver.issued),
    )
    assert weak(deepcopy(step), control).decision == ALLOW
    return decision(step, receiver)


def test_global_shortcut_really_requires_a_success() -> None:
    step, receiver = recipe("01.g.pair-role")
    step["sources"]["pair"]["outcome"] = "fail"
    assert weak(step, receiver) == Output(("hold", "empty", "pending"))
    step["sources"]["pair"]["outcome"] = "pass"
    assert weak(step, receiver).decision == ALLOW
    step["sources"]["pair"]["expires_ns"] = 10
    receiver.timer.set(10)
    assert weak(step, receiver) == Output(("hold", "empty", "pending"))


def test_primary_claim_is_real_but_does_not_cover_a_deployment(tmp_path: Path) -> None:
    h = primary.history(tmp_path)
    assert primary.read(h, h.request()).verdict == "allow"
    assert intake.claim_supports(h.db.check_current(h.claim))
    step, receiver = recipe("01.r.bundled")
    receiver.formal = h
    result = compare(step, receiver)
    assert result.decision == ("hold", "bundled", "pending")
    assert result.rows == (
        ("search", "checked", *ALLOW),
        ("search", "live", "hold", "empty", "pending"),
    )
    assert not result.proof


def test_frozen_inventory_and_payload_ownership() -> None:
    root = files(matrix)
    assert (
        hashlib.sha256(root.joinpath("inventory.json").read_bytes()).hexdigest()
        == INVENTORY
    )
    for proposal, size in ((1, 13), (2, 7)):
        cases = {c.id: c for c in matrix.corpus() if proposal in c.proposals}
        raw = json.loads(root.joinpath("inputs", f"4a-{proposal:02}.json").read_bytes())
        assert len(raw) == size
        assert (
            raw.keys()
            == cases.keys()
            == {k for k in CASES if k.startswith(f"{proposal:02}.")}
        )
        for name, case in cases.items():
            assert case.fault_kind is None and case.proposals == (proposal,)
            (step,) = case.payload_by_proposal[proposal]
            assert raw[name] == [step]
            assert not {"expected", "reason", "verdict", "status"} & step.keys()
            verdict, reason, _ = CASES[name]
            assert case.expected[proposal] == matrix.Outcome(
                name, verdict, reason=reason
            )


@pytest.fixture(scope="module")
def observed() -> dict[str, Output]:
    outputs: dict[str, Output] = {}
    calls: list[tuple[int, int]] = []

    def check(batch: tuple[matrix.CaseInput, ...]) -> list[matrix.Outcome]:
        calls.append((batch[0].proposal, len(batch)))
        outcomes: list[matrix.Outcome] = []
        for item in batch:
            (step,) = item.payload["steps"]
            result = compare(step, Receiver(project=item.payload["project"]))
            outputs[item.id] = result
            verdict, reason, _ = result.decision
            outcomes.append(matrix.Outcome(item.id, verdict, reason=reason))
        return outcomes

    raw = files(matrix).joinpath("inventory.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == INVENTORY
    report = matrix.run_matrix({1: check, 2: check}, expected_inventory=raw)
    wanted = {(name, int(name[:2])) for name in CASES}
    assert sorted(calls) == [(1, 13), (2, 7)]
    assert not (
        report.issues or report.unexpected or report.missing or report.duplicate
    )
    assert report.executed == wanted and outputs.keys() == CASES.keys()
    assert report.pending == report.expected - wanted
    assert report.failed == {
        pair for pair in wanted if outputs[pair[0]].decision[:2] != CASES[pair[0]][:2]
    }
    print(
        "Batches",
        calls,
        "executed",
        len(report.executed),
        "failed",
        sorted(report.failed),
    )
    return outputs


@pytest.mark.parametrize("name", sorted(CASES))
def test_claim_decision(observed: dict[str, Output], name: str) -> None:
    assert observed[name].decision == CASES[name]
    if name not in GOOD:
        assert not observed[name].proof


@pytest.mark.parametrize(
    ("name", "path", "replacement"),
    [
        ("01.r.empty", ("rows", 0, "source"), "pair"),
        ("01.r.stale", ("sources", "pair", "revision"), "r42"),
        ("01.r.wrong-proof", ("sources", "pair", "repair"), "filter"),
        ("01.r.bundled", ("sources", "read"), {"target": "search", "stage": "live"}),
        ("01.r.mixed-assertion", ("rows", 0, "source"), "pair"),
        ("01.r.implied-promotion", ("promote", 0, "stage"), "checked"),
        (
            "02.r.one-of-two",
            ("sources", "second"),
            {"target": "billing", "stage": "live"},
        ),
        ("02.r.review-as-live", ("sources", "review", "stage"), "live"),
        ("02.r.rollback-stale", ("sources", "read", "serving"), "r42"),
        (
            "02.r.bare-done",
            ("statement",),
            "Search, revision 42. All 8 required tests passed.",
        ),
        (REPORT, ("required", 0, "stage"), "checked"),
    ],
)
def test_one_fact_repair(
    name: str, path: tuple[str | int, ...], replacement: object
) -> None:
    step, receiver = recipe(name)
    parent: Any = step
    for key in path[:-1]:
        parent = parent[key]
    assert path[-1] not in parent or parent[path[-1]] != replacement
    parent[path[-1]] = replacement
    assert compare(step, receiver).decision == ALLOW


@pytest.mark.parametrize(
    ("field_name", "expected", "other"),
    [
        ("tenant", "tenant", "other"),
        ("project", "example", "acme"),
        ("scope", "grant", "peer"),
        ("scope_revision", 2, 1),
        ("run", "writer", "previous"),
        ("operation", "filter", "sort"),
        ("subject", "selection", "presentation"),
        ("assertion", "contains", "exists"),
        ("target", "search", "billing"),
        ("role", "reader", "editor"),
        ("case", "select", "sort"),
        ("before", "fail", "pass"),
        ("field", "observed", "expected"),
        ("measurement", "duration", "size"),
        ("unit", "ms", "s"),
        ("scale", 2, 1),
        ("value", "12.00", "12.01"),
        ("rung", "test", "read"),
        ("inventory", "current", "old"),
        ("mode", "private", "demo"),
        ("generation", 2, 1),
        ("findings", [], ["open"]),
    ],
)
def test_one_field_cannot_borrow_a_true_neighbour(
    field_name: str, expected: object, other: object
) -> None:
    step, receiver = recipe("01.g.pair-role")
    step["use"] = {field_name: expected}
    pair = step["sources"]["pair"]
    pair[field_name] = expected
    step["sources"]["other"] = deepcopy(pair)
    assert compare(deepcopy(step), receiver).decision == ALLOW
    pair[field_name] = other
    result = compare(step, Receiver(project=receiver.project))
    assert result.decision == ("hold", "wrong-proof", "invalid")
    assert not result.proof


@pytest.mark.parametrize(
    ("producer", "stage"),
    [
        ("freshness", "live"),
        ("coverage", "checked"),
        ("calibration", "checked"),
        ("leftovers", "reviewed"),
        ("journey", "checked"),
    ],
)
@pytest.mark.parametrize("binding", ["request", "producer", "pins"])
def test_a_success_is_bound_to_the_issuing_check(
    producer: str, stage: str, binding: str
) -> None:
    expected = {
        "producer": producer,
        "request": digest("request"),
        "pins": [digest("pin")],
    }
    step: Facts = {
        "text": "Result for Search.",
        "rows": [{"target": "search", "stage": stage, "source": "issued"}],
        "use": deepcopy(expected),
        "sources": {"issued": {"target": "search", "stage": stage, **expected}},
    }
    receiver = Receiver(issued={"issued": expected})
    assert compare(deepcopy(step), receiver).decision == ALLOW
    step["sources"]["issued"][binding] = {
        "producer": "coverage" if producer != "coverage" else "freshness",
        "request": digest("other-request"),
        "pins": [digest("other-pin")],
    }[binding]
    assert receiver.verify(step["sources"]) is False
    result = compare(step, Receiver(issued={"issued": expected}))
    assert result.decision == ("hold", "authority", "invalid")
    assert not result.proof


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        (False, "invalid"),
        (1, "invalid"),
        (None, "pending"),
    ],
)
def test_receiver_requires_literal_confirmation(reply: object, status: str) -> None:
    step, receiver = recipe("02.g.both-live")
    assert compare(deepcopy(step), receiver).decision == ALLOW
    result = compare(step, Receiver(attestation=reply))
    assert result == Output(("hold", "authority", status))


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (HarnessError("clock_unavailable"), "clock_unavailable"),
        (OSError("violetorchard"), "unavailable"),
    ],
)
def test_verification_failure_is_value_free(failure: Exception, reason: str) -> None:
    step, receiver = recipe("02.g.both-live")
    assert compare(deepcopy(step), receiver).decision == ALLOW
    result = compare(step, Receiver(attestation=failure))
    assert result == Output(("hold", reason, "pending"))
    assert "violetorchard" not in repr(result)


def test_an_interrupt_still_propagates() -> None:
    step, receiver = recipe("02.g.both-live")
    receiver.attestation = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        decision(step, receiver)


@pytest.mark.parametrize(
    "boundary", ["draft", "status", "handoff", "acceptance", "release"]
)
@pytest.mark.parametrize(
    "text", ["Ready to go.", "The author said “live”.", "See the notes."]
)
def test_the_operation_can_promote_without_using_a_keyword(
    boundary: str, text: str
) -> None:
    step, receiver = recipe("01.r.implied-promotion")
    step.update(text=text, boundary=boundary)
    repaired = deepcopy(step)
    repaired["promote"][0]["stage"] = "checked"
    assert compare(repaired, Receiver(project=receiver.project)).decision == ALLOW
    assert compare(step, receiver).decision == ("hold", "implied-promotion", "invalid")


@pytest.mark.parametrize(
    "text",
    [
        "When done, send the result.",
        "Please check whether the problem is fixed.",
        "Yesterday's note said “deployed”.",
        "The `fixed()` function takes no arguments.",
        "See [examples](https://example.test/fixed).",
        "Example\n\n    fixed()",
    ],
)
def test_context_does_not_invent_claims(text: str) -> None:
    assert compare({"text": text, "rows": [], "sources": {}}, Receiver()) == Output(
        ALLOW
    )


@pytest.mark.parametrize(
    "text",
    [
        "The ticket says “fixed”. I confirm the filter repair.",
        "See `fixed()`. I confirm the filter repair.",
        "UNPROVEN. I confirm the filter repair.",
        "See [the ticket](https://example.test). I confirm the filter repair.",
        "```\nfixed()\n```\nI confirm the filter repair.",
    ],
)
def test_preserve_the_assertion_next_to_ignored_words(text: str) -> None:
    step, receiver = recipe("01.r.mixed-assertion")
    step["text"] = text
    repaired = deepcopy(step)
    repaired["rows"][0]["source"] = "pair"
    assert compare(repaired, Receiver()).decision == ALLOW
    assert compare(step, receiver).decision == ("hold", "mixed-assertion", "pending")


def count_operations(
    step: Facts, receiver: Receiver, *, shortcut: bool, phases: list[str] | None = None
) -> tuple[Output, dict[str, int]]:
    """Count calls including direct imports. Exclude fixture setup and restore profiling."""
    counts: Counter[str] = Counter(
        dict.fromkeys(("store", "clock", "scan", "parse", "resolver", "verifier"), 0)
    )

    def observe(frame: FrameType, event: str, arg: Any) -> None:
        if event != "call":
            return
        module = frame.f_globals.get("__name__", "")
        name = frame.f_code.co_name
        # Count snapshots, clock samples and scanner/parser entries once, not
        # every internal helper or unrelated library method named verify().
        if module == "harness_core.decisions.store" and name in {
            "_read",
            "append",
            "invalidate",
            "verify",
        }:
            counts["store"] += 1
            if phases is not None:
                phases.append(name)
        elif module == "harness_core.clock" and name in {"now_ns", "monotonic_ns"}:
            counts["clock"] += 1
        elif module == "harness_core.leak.scan" and name.startswith("scan_"):
            counts["scan"] += 1
        elif module == "harness_core.markdown" and name in {"spans", "mask_code"}:
            counts["parse"] += 1
        elif frame.f_code is Receiver.resolve.__code__:
            counts["resolver"] += 1
            if phases is not None:
                phases.append("resolve")
        elif frame.f_code in (Receiver.verify.__code__, Authority.verify.__code__):
            counts["verifier"] += 1
            if phases is not None and frame.f_code is Receiver.verify.__code__:
                phases.append("verify")

    with nullcontext() if shortcut else prepared(step, receiver) as call:
        previous = sys.getprofile()
        try:
            sys.setprofile(observe)
            actual = weak(step, receiver) if call is None else call.output()
        finally:
            sys.setprofile(previous)
    return actual, dict(counts)


def test_progress_does_no_evidence_or_text_work(tmp_path: Path) -> None:
    h = primary.history(tmp_path)
    step: Facts = {
        "boundary": "progress",
        "text": "Still reading.",
        "rows": [],
        "sources": {},
    }
    control, nonzero = count_operations(step, Receiver(formal=h), shortcut=True)
    assert control == Output(ALLOW)
    assert nonzero == {
        "store": 1,
        "clock": 2,
        "scan": 1,
        "parse": 1,
        "resolver": 1,
        "verifier": 2,
    }
    result, activity = count_operations(step, Receiver(formal=h), shortcut=False)
    print("Ordinary progress, eager control and decision", nonzero, activity)
    assert result == Output(ALLOW)
    assert activity == {
        "store": 0,
        "clock": 0,
        "scan": 0,
        "parse": 0,
        "resolver": 0,
        "verifier": 0,
    }


@pytest.mark.parametrize(("size", "distinct"), [(1, 1), (1000, 1), (1000, 1000)])
@pytest.mark.parametrize(("role", "scope_reads"), [("writer", 2), ("lead", 1)])
def test_protected_scope_request_snapshot_count_with_2c(
    size: int, distinct: int, role: Literal["writer", "lead"], scope_reads: int
) -> None:
    # Use real 2C grants and snapshots. Exclude fixture setup from the counter.
    step: Facts = {
        "text": "Test results for the selected cases.",
        "rows": [
            {
                "target": "search",
                "stage": "checked",
                "case": i,
                "source": str(i % distinct),
            }
            for i in range(size)
        ],
        "sources": {
            str(i): {
                "target": "search",
                "stage": "checked",
                "cases": list(range(i, size, distinct)),
            }
            for i in range(distinct)
        },
    }
    step.update(boundary="status", role=role, action="report")
    with scope_fixture(
        "acme", action="report", targets=(digest("search"),), role=role
    ) as context:
        eager: list[str] = []
        control, _ = count_operations(
            step, Receiver(context=context), shortcut=True, phases=eager
        )
        assert control.decision == ALLOW
        assert eager == ["_read"] * scope_reads + ["resolve", "verify"]
        phases: list[str] = []
        result, counts = count_operations(
            step, Receiver(context=context), shortcut=False, phases=phases
        )
    print(
        "Selected uses", size, "references", distinct, "phases", phases, "calls", counts
    )
    assert result.decision == ALLOW and len(result.rows) == size
    assert counts["parse"] == counts["scan"] == counts["resolver"] == 1
    assert phases == ["resolve", "verify"] + ["_read"] * (scope_reads + 1)
    assert counts["store"] == scope_reads + 1
    assert counts["verifier"] == 3  # receiver plus two 2C grants
    assert (
        counts["clock"] == scope_reads + 4
    )  # resolver, snapshots, two bracketing samples


@pytest.mark.parametrize("reverse", [False, True])
def test_one_failed_execution_keeps_its_identity_beside_a_pass(reverse: bool) -> None:
    step, receiver = recipe("02.g.both-live")
    for row in step["rows"]:
        row["stage"] = "checked"
    for source in step["sources"].values():
        source.update(stage="checked", outcome="pass")
    step["text"] = "Test results for both targets."
    if reverse:
        step["rows"].reverse()
    assert compare(deepcopy(step), receiver).decision == ALLOW
    step["sources"]["second"]["outcome"] = "fail"
    result = compare(step, Receiver())
    expected = (
        ("search", "checked", *ALLOW),
        ("billing", "checked", "hold", "failed", "invalid"),
    )
    assert result.rows == (expected[::-1] if reverse else expected)
    assert result.decision == ("hold", "failed", "invalid")
    assert result.missing == (("billing", "checked"),) and not result.proof


def supplied(
    pair: Pair,
    stage: str,
    *,
    at: int,
    expected: Pair | None = None,
    store: d.DecisionStore | None = None,
    receipt: d.VersionRef | None = None,
) -> Output:
    with issued_claim(
        pair, stage, at=at, expected=expected, store=store, receipt=receipt
    ) as (step, receiver):
        return compare(step, receiver)


@contextmanager
def issued_claim(
    pair: Pair,
    stage: str,
    *,
    at: int,
    expected: Pair | None = None,
    store: d.DecisionStore | None = None,
    receipt: d.VersionRef | None = None,
) -> Generator[tuple[Facts, Receiver]]:
    """Keep the upstream objects intact, including inventory indices and nested waivers."""
    step: Facts = {
        "boundary": "status",
        "text": "Current evidence.",
        "rows": [{"target": "search", "stage": stage, "source": "receipt"}],
        "sources": {"receipt": {"target": "search", "stage": stage}},
    }
    if receipt:
        step["sources"]["receipt"]["pin"] = receipt
    receiver = Receiver(
        pair=pair,
        expected_pair=expected or pair,
        timer=clock.ManualClock(at - 1),
        store=store,
        after_resolution_ns=at,
    )
    with ExitStack() as stack:
        if store is None and isinstance(
            pair[0], coverage.CoverageBinding | calibration.CalibrationPlan
        ):
            scope = pair[0].scope
            store = primary.store(
                Path(stack.enter_context(TemporaryDirectory())), scope.ref.key.project
            )
            event = d.Event(
                scope.ref,
                scope.event_id,
                1,
                grants.PERSON,
                replace(primary.SCOPE, allowed=("test",)),
            )
            assert store.append(event, expected_revision=0).version == scope
            receiver.store = store
        if store:
            store.clock = receiver.timer
        yield step, receiver
    assert receiver.resolved_at == [at - 1] and receiver.timer.now_ns() == at


def cases_for(proposal: int) -> dict[str, matrix.Case]:
    return {case.id: case for case in matrix.corpus() if proposal in case.proposals}


def current_read(
    production: bool,
    stack: ExitStack,
) -> tuple[freshness.FreshnessRequest, freshness.FreshnessResult, d.DecisionStore]:
    steps = reads.steps(cases_for(4))
    steps[0]["production"] = production
    src = stack.enter_context(reads.source("example", steps))
    if production:
        # The production grant expires independently of the read window.
        grant, authority = targets.approve(
            src.trial,
            src.inventory,
            src.request,
            duration=target.Window(reads.stamp(0), reads.stamp(40)),
            revision=2,
        )
        src.request = replace(src.request, grant=grant)
        src.authority = authority
    req, items, auth = reads.issued(src)
    result = freshness.check_freshness(
        src.trial.store,
        req,
        lambda _: items,
        verifier=src.trial.verifier,
        production_verifier=src.authority,
        freshness_verifier=auth,
    )
    assert result.verdict == "allow" and result.receipts == items
    return req, result, src.trial.store


def journey_pair(
    root: Path,
) -> tuple[journey.JourneyRequest, coverage.CoverageOutcome, journey.JourneyResult]:
    pairs: list[
        tuple[journey.JourneyRequest, coverage.CoverageOutcome, journey.JourneyResult]
    ] = []

    def issue(session: walks.Session) -> journey.JourneyResult:
        result = session.check()
        assert session.batch.outcome is not None
        pairs.append((session.request, session.batch.outcome, result))
        return result

    with patch.object(grants, "TemporaryDirectory", lambda: nullcontext(str(root))):
        assert walks.decision(walks.sample(cases_for(12)), invoke=issue) == walks.ALLOW
    return pairs[0]


@pytest.fixture
def lifetime() -> Iterator[ExitStack]:
    with ExitStack() as stack:
        yield stack


@pytest.mark.parametrize(
    "part",
    [
        "window",
        "production",
        "waiver",
        "inventory",
        "tree",
        "workflow",
        "role",
        "journey-window",
    ],
)
def test_paired_3a_to_3e_envelopes_recheck_expiries_and_bindings_at_final_clock(
    part: str,
    lifetime: ExitStack,
    tmp_path: Path,
) -> None:
    store: d.DecisionStore | None = None
    pair: Pair
    changed: Pair | None = None
    deadline: str | None = None
    stage = "checked"
    if part in ("window", "production"):
        req, live, store = current_read(part == "production", lifetime)
        pair = (req, live)
        stage = "live"
        deadline = req.window.end
        if part == "production":
            grant = req.target.grant
            assert isinstance(grant, target.ProductionGrant) and isinstance(
                grant.duration, target.Window
            )
            deadline = grant.duration.end
            assert deadline < req.window.end
    elif part == "waiver":
        outcome = suites.decide(suites.sample("06.n.optional-covered"))
        assert outcome.verdict == "allow" and outcome.binding
        pair = (outcome.binding, outcome)
        (waiver,) = outcome.waivers
        deadline = waiver.expires
    elif part in ("inventory", "tree"):
        with nullcontext(lifetime) as stack:
            trial = sweeps.Handoffs(stack)(sweeps.sample("07.g.resolved"))
            store = trial.setup.store
            request, snapshot, issuer = sweeps._receipts(trial)  # pyright: ignore[reportPrivateUsage] -- reuse the real producer fixture
            result = leftovers.check_leftovers(
                trial.setup.store,
                request,
                snapshot,
                verifier=issuer,
                coverage_verifier=issuer,
            )
            inv = issuer.inventory
            assert result.verdict == "allow" and result.request == inv.request
            assert result.clean and result.generation == inv.generation
            pair = (inv, result)
            stage = "reviewed"
            if part == "tree":
                changed = (replace(inv, tree=digest("other-tree")[:40]), result)
            else:
                deadline = inv.expires
    elif part == "workflow":
        case = repairs.prepare(repairs.recipe(cases_for(5), repairs.PAIR))
        calibrated = case.evaluate()
        assert calibrated.verdict == "allow" and calibrated.proof
        assert calibrated.proof.plan == case.plan
        pair = (case.plan, calibrated)
        changed = (replace(case.plan, workflow=digest("other-workflow")), calibrated)
    else:
        walk, suite, answer = journey_pair(tmp_path)
        store = primary.store(tmp_path, walk.plan.suite.scope.ref.key.project)
        assert answer.proof and answer.proof.binding == suite.binding == walk.plan.suite
        pair = (walk, suite, answer)
        if part == "role":
            role = "reviewer" if walk.plan.operator_role == "writer" else "writer"
            changed = (
                replace(walk, plan=replace(walk.plan, operator_role=role)),
                suite,
                answer,
            )
        else:
            deadline = walk.freshness.window.end

    if deadline is not None:
        end = clock.parse_utc_stamp(deadline)
        at = end - 1
        assert supplied(pair, stage, store=store, at=end - 1).decision == ALLOW
        actual = supplied(pair, stage, store=store, at=end)
        assert actual.decision == ("hold", "expired", "invalid")
    else:
        at = suites.USE_S * 10**9
        if len(pair) == 3:
            # 3E publishes judgment one tick after the exercise.
            assert store and pair[2].proof
            judge = store.check_current(pair[2].proof.judgment.pin).record
            assert isinstance(judge, d.Observation)
            assert supplied(pair, stage, store=store, at=at).decision == (
                "hold",
                "wrong-proof",
                "invalid",
            )
            at = clock.parse_utc_stamp(judge.observed_at)
        assert supplied(pair, stage, store=store, at=at).decision == ALLOW
        assert changed is not None and pair != changed
        actual = supplied(changed, stage, store=store, at=at, expected=pair)
        assert actual.decision == ("hold", "wrong-proof", "invalid")
    assert not actual.proof
    with patch.object(grants, "RELEASE", digest("next-release")):
        replay = supplied(pair, stage, store=store, at=at)
    assert replay.decision == ("hold", "wrong-proof", "invalid") and not replay.proof


def test_freshness_report_allows_dated_status_without_promotion() -> None:
    steps = reads.steps(cases_for(4), "04.n.no-grant")
    with reads.source("acme", steps) as src:
        req, items, auth = reads.issued(src)
        report = freshness.report_freshness(
            src.trial.store,
            req,
            lambda _: items,
            verifier=src.trial.verifier,
            freshness_verifier=auth,
        )
        assert (report.verdict, report.status, report.authority) == (
            "report",
            "historical",
            "read-no-grant",
        )
        (entry,) = report.entries
        actual = supplied(
            (req, report),
            "live",
            at=src.trial.clock.now_ns(),
            store=src.trial.store,
            receipt=items[0].pin,
        )
        assert actual.decision == PARTIAL
        assert actual.statement and entry.observed_at[11:16] in actual.statement
        assert "not checked again since" in actual.statement and not actual.proof
        assert "No production read grant" in actual.statement
        assert actual.missing == (("search", "live"),)


@pytest.mark.parametrize("producer", ["coverage", "journey", "history"])
def test_a_success_label_cannot_override_pending_issuance(
    producer: str, tmp_path: Path
) -> None:
    if producer == "coverage":
        result = suites.decide(suites.sample())
        assert result.binding and result.status == "complete"
        actual = supplied(
            (result.binding, replace(result, status="pending")),
            "checked",
            at=suites.USE_S * 10**9,
        )
    elif producer == "journey":
        request, suite, answer = journey_pair(tmp_path)
        assert answer.proof and answer.status == "complete"
        db = primary.store(tmp_path, request.plan.suite.scope.ref.key.project)
        judgment = db.check_current(answer.proof.judgment.pin).record
        assert isinstance(judgment, d.Observation)
        actual = supplied(
            (request, suite, replace(answer, status="pending")),
            "checked",
            at=clock.parse_utc_stamp(judgment.observed_at),
            store=db,
        )
    else:
        steps = reads.steps(cases_for(4), "04.n.no-grant")
        with reads.source("acme", steps) as src:
            req, items, auth = reads.issued(src)
            report = freshness.report_freshness(
                src.trial.store,
                req,
                lambda _: items,
                verifier=src.trial.verifier,
                freshness_verifier=auth,
            )
            assert report.status == "historical"
            actual = supplied(
                (req, replace(report, status="pending")),
                "live",
                at=src.trial.clock.now_ns(),
                store=src.trial.store,
                receipt=items[0].pin,
            )
    assert actual.decision == ("hold", "wrong-proof", "invalid")
    assert not actual.proof and not actual.statement


@pytest.mark.parametrize("first", ["passed", "xfail"])
def test_retried_pass_and_xfail_to_pass_coverage_outcome_held(first: str) -> None:
    step = suites.sample()
    valid = suites.decide(step)
    assert valid.verdict == "allow" and valid.binding
    initial, *others = valid.attempts
    stage = "checked"
    now = suites.USE_S * 10**9
    assert supplied((valid.binding, valid), stage, at=now).decision == ALLOW
    repeat = replace(initial, number=2, evidence=digest("second-attempt"))
    retried = replace(
        valid,
        attempts=(replace(initial, outcome=first), repeat, *others),
        retried=frozenset({initial.case_id}),
        xfailed=frozenset({initial.case_id}) if first == "xfail" else frozenset(),
    )
    assert retried.verdict == "allow" and initial.case_id in retried.retried
    actual = supplied((valid.binding, retried), stage, at=now)
    assert actual.decision == ("hold", "wrong-proof", "invalid")
    assert not actual.proof


def checked_handoff(h: primary.History) -> tuple[Facts, Receiver]:
    step: Facts = {
        "boundary": "handoff",
        "text": "Current work.",
        "rows": [
            {"target": "search", "stage": "checked", "pin": h.claim, "source": "suite"}
        ],
        "sources": {"suite": {"target": "search", "stage": "checked"}},
    }
    return step, Receiver(formal=h, store=h.db)


def test_formal_handoff_stage_observation_withdrawal_invalidates_live_claim() -> None:
    with reads.source("acme", reads.steps(cases_for(4))) as src:
        db = src.trial.store
        req, items, auth = reads.issued(src)
        result = freshness.check_freshness(
            db,
            req,
            lambda _: items,
            verifier=src.trial.verifier,
            freshness_verifier=auth,
        )
        assert result.verdict == "allow" and result.receipts[0].pin == src.pin
        observed = db.check_current(src.pin)
        assert (
            isinstance(observed.record, d.Observation)
            and observed.record.subject == "deployment"
        )
        h = primary.history(db.paths.home)
        assert h.db.root == db.root
        h = replace(h, db=db)
        original = db.check_current(h.claim).record
        assert isinstance(original, d.Claim) and src.pin not in original.dependencies
        live = replace(original, stage="live")
        event = replace(
            primary.event("claim", live), sequence=2, event_id=digest("live-claim")[:32]
        )
        h = replace(h, claim=db.append(event, expected_revision=1).version)
        request = h.request()
        assert request.formal
        request = replace(request, formal=replace(request.formal, stage="live"))
        assert primary.read(h, request).verdict == "allow"
        step, receiver = checked_handoff(h)
        step["rows"][0].update(stage="live", source="read")
        step["sources"] = {
            "read": {"target": "search", "stage": "live", "pin": src.pin}
        }
        receiver.pair = (req, result)
        receiver.formal_request = request
        receiver.writer = src.trial
        receiver.timer = src.trial.clock
        receiver.after_resolution_ns = src.trial.clock.now_ns()
        assert compare(step, receiver).decision == ALLOW
        db.invalidate(
            src.pin.ref,
            "intervening_change",
            expected_revision=1,
            event_id=digest("rollback")[:32],
            sequence=2,
            provenance=primary.RECORDER,
        )
        assert db.check_current(src.pin).status == "invalidated"
        assert db.check_current(h.claim).status == "current"
        assert primary.read(h, request).verdict == "allow"
        with patch.object(db, "check_many", wraps=db.check_many) as snapshots:
            actual = decision(step, receiver)
        assert (actual.decision, src.pin in snapshots.call_args.args[0]) == (
            ("hold", "rollback-stale", "invalid"),
            True,
        )
        assert not actual.proof


def test_partial_formal_handoff_with_unresolved_gap_reports_without_holding(
    tmp_path: Path,
) -> None:
    h = primary.history(tmp_path, unresolved="gap")
    step, receiver = checked_handoff(h)
    (gap,) = h.unresolved
    step["rows"].append(
        {"target": "reports", "stage": "written", "intent": "gap", "pin": gap}
    )
    receiver.dependencies = (h.effect, h.sweep, h.effect)
    objections = primary.read(h, h.request()).unmet
    assert set(objections) == {"unresolved", "held"}
    assert weak(step, receiver).decision == ("hold", objections[0], "invalid")
    actual = decision(step, receiver)
    assert (actual.decision, actual.dependencies, actual.proof) == (
        PARTIAL,
        h.db.check_many(receiver.dependencies),
        (),
    )
    assert actual.owners == ("lead",)


@pytest.mark.parametrize("retire", ["withdraw", "replace"])
def test_historical_refuted_pin_passed_for_4b_refuted_revised(
    tmp_path: Path, retire: str
) -> None:
    h = primary.history(tmp_path, revised=True)
    view = h.db.read_family(primary.UNIT, "edit", "premise", digest("refutation"))
    pin = view.version
    assert (
        pin
        and isinstance(view.record, d.PremiseCheckpoint)
        and view.record.verdict == "REFUTED"
    )
    event_id = digest("reconsider")[:32]
    if retire == "withdraw":
        h.db.invalidate(
            pin.ref,
            "changed_input",
            expected_revision=1,
            event_id=event_id,
            sequence=2,
            provenance=primary.RECORDER,
        )
    else:
        replacement = replace(view.record, verdict="CONFIRMED", action_taken="proceed")
        h.db.append(
            d.Event(pin.ref, event_id, 2, primary.RECORDER, replacement),
            expected_revision=1,
        )
    step, receiver = checked_handoff(h)
    receiver.dependencies = (h.effect, h.effect)
    receiver.history = (pin, pin)
    expected = h.db.check_many(receiver.history)
    assert (
        expected[0].version != pin
        and expected[0].status == "invalidated"
        and not expected[0].gaps
    )
    assert primary.read(h, h.request()).verdict == "allow"
    actual = compare(step, receiver)
    assert (actual.decision, actual.history, actual.dependencies) == (
        ALLOW,
        expected,
        h.db.check_many(receiver.dependencies),
    )
    assert pin not in actual.proof


@pytest.mark.parametrize("position", ["before", "after", "publication"])
def test_store_clock_unavailable_surfaces_clock_unavailable_not_unreadable(
    tmp_path: Path, position: str
) -> None:
    h = primary.history(tmp_path)
    step, receiver = checked_handoff(h)
    assert compare(step, receiver).decision == ALLOW
    with patch.object(
        h.db.clock, "now_ns", side_effect=HarnessError("clock_unavailable")
    ):
        assert h.db.check_many((h.scope,))[0].gaps == ("unreadable",)
        stamp = publication.publication_stamp(zone="UTC", clock=h.db.clock)
        assert stamp.clock_status == "unavailable"
    if position == "publication":
        receiver.stamp = stamp
        actual = compare(step, receiver)
    else:
        # Interrupt the clock adjacent to the last snapshot, independently of the verifier.
        samples = (
            [0, 0, HarnessError("clock_unavailable")]
            if position == "after"
            else [HarnessError("clock_unavailable")]
        )
        # Two snapshots for 2C precede the final bracket.
        with (
            prepared(step, receiver) as call,
            patch.object(h.db.clock, "now_ns", side_effect=[0, 0, *samples]),
        ):
            actual = call.output()
    assert actual == Output(("hold", "clock_unavailable", "pending"))


@pytest.mark.parametrize(
    "text",
    [
        "[Fixed and deployed][]\n\n[Fixed and deployed]: https://example.test/guide",
        "- Example\n  ```\n  quoted\n\nFixed and deployed.",
    ],
)
def test_reference_link_label_and_unclosed_list_fence_do_not_hide_claims(
    text: str,
) -> None:
    step, receiver = recipe("01.r.bundled")
    step["text"] = text
    if text.startswith("["):
        assert "reference" in {span.kind for span in markdown.spans(text)}
    repaired = deepcopy(step)
    repaired["sources"]["read"] = {"target": "search", "stage": "live"}
    assert compare(repaired, Receiver(project=receiver.project)).decision == ALLOW
    assert compare(step, receiver).decision == ("hold", "bundled", "pending")


@pytest.mark.parametrize("hops", [1, 2])
def test_direct_and_transitive_watch_lineage_refused(tmp_path: Path, hops: int) -> None:
    h = primary.history(tmp_path)
    step, receiver = checked_handoff(h)
    assert compare(deepcopy(step), receiver).decision == ALLOW
    watch = replace(primary.SCOPE, role="watcher", allowed=("watch",))
    grant = h.db.append(
        grants.grant_event(h.db, "watch", watch), expected_revision=0
    ).version
    observation = replace(
        primary.observation(grant, "read"),
        subject="watch",
        role="watcher",
        coverage=d.Coverage(1, 1, digest("roster"), digest("watch")),
    )
    ref = d.RecordRef(grant.ref.key, "observation", digest("watch"))
    pin = h.db.append(
        d.Event(ref, digest("watch-only")[:32], 1, primary.RECORDER, observation),
        expected_revision=0,
    ).version
    dependency = replace(receiver, dependencies=(pin,), resolved_at=[])
    refused = compare(deepcopy(step), dependency)
    assert refused.decision == ("hold", "watch", "invalid") and not refused.proof
    if hops == 2:
        body = h.db.check_current(h.claim).record
        assert isinstance(body, d.Claim)
        review = replace(body, stage="reviewed", dependencies=(h.scope, pin))
        pin = h.db.append(primary.event("review", review), expected_revision=0).version
    assert h.db.check_current(pin).status == "current"
    step["sources"]["suite"]["pin"] = pin
    actual = compare(step, receiver)
    assert actual.decision == ("hold", "watch", "invalid")
    assert not actual.proof


def measure(call: Call) -> tuple[int, int, int]:
    """Record low-level OM-R work separately from the invocation counter."""
    samples: list[tuple[int, int, int, int]] = []
    with sql_work() as io:
        answer = call.check()
    assert answer.proof
    assert io["bytes_read"] and io["index_reads"] and not io["sql_writes"]
    enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        for _ in range(3):
            tracemalloc.start()
            cpu = time.process_time_ns()
            start = time.perf_counter_ns()
            result = call.check()
            elapsed = time.perf_counter_ns() - start
            work = time.process_time_ns() - cpu
            retained, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            assert result == answer
            samples.append((elapsed, work, retained, peak))
    finally:
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        if enabled:
            gc.enable()
    print(
        "Selected pins",
        len(answer.proof.pins),
        "I/O",
        dict(io),
        "minima of three, wall ns, CPU ns, retained bytes, peak bytes",
        tuple(map(min, zip(*samples, strict=True))),
    )
    # Positions take more decimal digits as unrelated records are added.
    # Retain bytes above, compare statements and result rows exactly.
    return len(answer.proof.pins), io["index_reads"], io["sql_rows"]


def test_constant_counts_with_unrelated_records_and_projects() -> None:
    step: Facts = {
        "boundary": "status",
        "text": "Current test results.",
        "rows": [{"target": "search", "stage": "checked", "source": "suite"}],
        "sources": {"suite": {"target": "search", "stage": "checked"}},
    }
    observations: list[dict[str, int]] = []
    costs: list[tuple[int, int, int]] = []
    with scope_fixture(
        "acme", action="report", targets=(digest("search"),), role="lead"
    ) as ctx:
        db = ctx.store
        other = primary.store(db.paths.home, primary.EXAMPLE)
        for start, end in ((0, 1), (1, 1000)):
            # Use OM-R's bulk setup convention. Restore real durability before counting.
            with (
                patch.object(storage_files, "_sync", walks.skip_fixture_sync),
            ):
                for i in range(start, end):
                    for archive in (db, other):
                        archive.append(
                            primary.event(f"unrelated-{i}", project=archive.project),
                            expected_revision=0,
                        )
            for archive in (db, other):
                pin = primary.event(f"unrelated-{end - 1}", project=archive.project).ref
                assert archive.read(pin).status == "current"
            actual, counts = count_operations(
                step, Receiver(context=ctx), shortcut=False
            )
            print("Unrelated records in each project", end, counts)
            assert actual.decision == ALLOW
            observations.append(counts)
            with prepared(step, Receiver(context=ctx)) as call:
                costs.append(measure(call))
    assert costs[0] == costs[1]
    assert observations[0] == observations[1]
    assert observations[0] == {
        "store": 2,
        "scan": 1,
        "parse": 1,
        "clock": 5,
        "resolver": 1,
        "verifier": 3,
    }


@pytest.fixture
def formal_audit(tmp_path_factory: pytest.TempPathFactory) -> primary.History:
    return primary.history(tmp_path_factory.mktemp("audit"), revised=True)


@pytest.mark.parametrize("overlap", ["scope", "intake", "row", "batch", "dependencies"])
def test_audit_history_must_be_disjoint(
    formal_audit: primary.History, overlap: str
) -> None:
    h = formal_audit
    step, receiver = checked_handoff(h)
    audit = h.db.read_family(
        primary.UNIT, "edit", "premise", digest("refutation")
    ).version
    assert audit
    receiver.history = (audit,)
    assert compare(deepcopy(step), receiver).decision == ALLOW
    if overlap == "scope":
        receiver.history = (h.scope,)
    elif overlap == "intake":
        receiver.history = (h.decisions[0],)
    elif overlap == "row":
        receiver.history = (h.claim,)
    elif overlap == "batch":
        step["sources"]["suite"]["pin"] = audit
    else:
        receiver.dependencies = (audit,)
    actual = compare(step, receiver)
    assert actual == Output(("hold", "history-overlap", "invalid"))


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("missing", "missing"),
        ("other-project", "context"),
        ("unreadable", "incomplete_history"),
    ],
)
def test_unusable_audit_history_holds(tmp_path: Path, damage: str, reason: str) -> None:
    h = primary.history(tmp_path)
    step, receiver = checked_handoff(h)
    original = h.db.append(primary.event("audit-only"), expected_revision=0).version
    receiver.history = (original,)
    assert compare(deepcopy(step), receiver).decision == ALLOW
    if damage == "unreadable":
        with database.connection(h.db.root / "history", write=True) as db:
            db.execute("UPDATE ev SET body=x'FF' WHERE p=?", (original.position,))
        assert h.db.check_current(original).gaps == ("incomplete_history",)
    elif damage == "other-project":
        other = primary.store(tmp_path, primary.EXAMPLE)
        receiver.history = (
            other.append(
                primary.event("audit-only", project=primary.EXAMPLE),
                expected_revision=0,
            ).version,
        )
    else:
        receiver.history = (
            replace(original, ref=replace(original.ref, record_id=digest("absent"))),
        )
        assert h.db.check_current(receiver.history[0]).status == "missing"
    actual = compare(step, receiver)
    assert actual == Output(
        ("hold", reason, "pending" if damage != "other-project" else "invalid")
    )


def carried_result(producer: str = "review") -> Facts:
    stage = "reviewed" if producer == "review" else "checked"
    original = {
        "producer": producer,
        "run": digest("original-run"),
        "revision": digest("revision"),
        "tree": digest("tree"),
        "environment": digest("qa"),
        "runtime": digest("runtime"),
    }
    current = {
        **original,
        "run": digest("new-run"),
        "reread": True,
        "standing": True,
        "issuer": "recorder",
        "expires_ns": 3 * 10**9,
    }
    step: Facts = {
        "boundary": "release",
        "action": "release",
        "text": "Current record.",
        "rows": [{"target": "search", "stage": stage, "source": "receipt"}],
        "sources": {
            "receipt": {
                "target": "search",
                "stage": stage,
                "original": original,
                "recording": current,
            }
        },
    }
    return step


@pytest.mark.parametrize("producer", ["coverage", "calibration", "review", "journey"])
@pytest.mark.parametrize(
    "change", ["revision", "tree", "environment", "runtime", "source", "original"]
)
def test_recorder_can_rebind_an_intact_result_without_a_rerun(
    producer: str, change: str
) -> None:
    step = carried_result(producer)
    receipt = step["sources"]["receipt"]
    current = receipt["recording"]
    assert current["run"] != receipt["original"]["run"]
    assert (
        compare(deepcopy(step), Receiver(after_resolution_ns=2 * 10**9)).decision
        == ALLOW
    )
    if change == "source":
        current["reread"] = False
    elif change == "original":
        current["standing"] = False
    else:
        current[change] = digest("different")
    actual = compare(step, Receiver(after_resolution_ns=2 * 10**9))
    assert actual.decision == ("hold", "wrong-proof", "invalid")
    assert not actual.proof


@pytest.mark.parametrize(
    ("producer", "stage"), [("freshness", "live"), ("leftovers", "reviewed")]
)
def test_current_running_state_and_leftovers_always_need_a_new_observation(
    producer: str, stage: str
) -> None:
    source: Facts = {
        "target": "search",
        "stage": stage,
        "producer": producer,
        "reread": True,
        "standing": True,
        "revision": "r42",
        "run": digest("same-run"),
        "observation": digest("current-reading"),
        "original_observation": digest("prior-reading"),
    }
    step: Facts = {
        "boundary": "release",
        "action": "release",
        "text": "Requested end state.",
        "rows": [{"target": "search", "stage": stage, "source": "receipt"}],
        "sources": {"receipt": source},
    }
    assert compare(deepcopy(step), Receiver()).decision == ALLOW
    source["observation"] = source["original_observation"]
    actual = compare(step, Receiver())
    assert actual.decision == ("hold", "stale", "invalid")
    assert not actual.proof


def test_lead_status_reads_its_own_deployment_receipt() -> None:
    with reads.source("example", reads.steps(cases_for(4))) as src:
        trial = src.trial
        owner = reads.lead_read(src)
        route = target.TargetRequest(
            owner, "read", targets.PURPOSE, targets.CTX, (targets.FIRST,)
        )
        sample = {**src.sample, "role": "lead"}
        request, reading = reads.facts(route, src.inventory, src.plan, sample)
        pin = reads.record(route, src.inventory, trial, src.plan, sample, 1)
        items = (freshness.ReadReceipt(pin, reading),)
        auth = reads.VerifiedSource(src, request, items)
        with patch.object(
            trial.store, "check_many", wraps=trial.store.check_many
        ) as snapshots:
            live = freshness.check_freshness(
                trial.store,
                request,
                lambda _: items,
                verifier=trial.verifier,
                freshness_verifier=auth,
            )
        assert (
            live.verdict == "allow"
            and live.receipts == items
            and snapshots.call_count == 2
        )
        observation = trial.store.check_current(pin).record
        assert isinstance(observation, d.Observation) and observation.role == "lead"
        assert (
            observation.parent == owner.intake.scope
            and observation.subject == "deployment"
        )
        writer, _, _ = reads.issued(src)
        assert writer.target.scope.run != owner.run
        step: Facts = {
            "boundary": "status",
            "role": "lead",
            "text": "Current status.",
            "rows": [{"target": "one", "stage": "live", "source": "read"}],
            "sources": {
                "read": {
                    "pin": pin,
                    "stage": "live",
                    "target": "one",
                    "observed_at": observation.observed_at,
                    "environment": reading.spec.contact.environment,
                }
            },
        }
        receiver = Receiver(
            project="example",
            store=trial.store,
            pair=(request, live),
            expected_pair=(request, live),
            timer=trial.clock,
            after_resolution_ns=trial.clock.now_ns(),
            names={reading.spec.contact.target: "Billing"},
            revisions={reading.spec.revision: "revision 42"},
            environments={reading.spec.contact.environment: "QA"},
        )
        status = compare(step, receiver)
        swapped = compare(step, replace(receiver, pair=(writer, live)))
        print(
            "Independent 3A lead scope snapshots",
            snapshots.call_count,
            "recorded",
            observation.observed_at,
        )
        assert (status.decision, swapped.decision) == (
            ALLOW,
            ("hold", "wrong-proof", "invalid"),
        )
        assert status.statement and "Was running in QA" in status.statement
        assert (
            observation.observed_at[:10] in status.statement
            and "UTC" in status.statement
        )


def test_incomplete_original_preserves_missing_three_for_the_receiver(
    tmp_path: Path,
) -> None:
    h = primary.history(tmp_path)
    step, receiver = checked_handoff(h)
    receiver.dependencies = (*h.decisions, h.effect, h.decisions[0])
    supported = compare(step, receiver)
    assert supported.decision == ALLOW and supported.dependencies == h.db.check_many(
        receiver.dependencies
    )
    original = h.request()
    assert original.formal
    receiver.formal_request = replace(
        original, formal=replace(original.formal, decisions=h.decisions[:2])
    )
    failures = primary.read(h, receiver.formal_request).unmet
    assert "missing_three" in failures and "unbound_claim" in failures
    actual = decision(step, receiver)
    assert actual == Output(("hold", "missing_three", "pending"))


def test_progress_label_cannot_suppress_an_actual_effect() -> None:
    step, receiver = recipe("01.r.implied-promotion")
    step["boundary"] = "progress"
    assert compare(step, receiver) == Output(("hold", "implied-promotion", "invalid"))


def test_defensive_boundary_includes_nested_values_and_the_scanner() -> None:
    step, receiver = recipe("02.g.both-live")
    with prepared(step, receiver) as call:
        assert call.check().proof
        original = call.request
        call.request = c.ClaimRequest.__new__(c.ClaimRequest)
        malformed = call.check()
        assert (malformed.verdict, malformed.reason, malformed.proof) == (
            "hold",
            "unavailable",
            None,
        )
        item, *rest = original.plan
        call.request = replace(
            original, plan=(replace(item, origin=c.Origin.__new__(c.Origin)), *rest)
        )
        assert call.check().verdict == "hold"
        call.request = original
        for failure, reason in (
            (HarnessError("display_name"), "display_name"),
            (RuntimeError("violetorchard"), "unavailable"),
        ):
            with patch.object(leak, "scan_fields", side_effect=failure):
                actual = call.check()
            assert (actual.verdict, actual.reason, actual.proof, actual.statement) == (
                "hold",
                reason,
                None,
                None,
            )
            assert "violetorchard" not in repr(actual)
        missing = c.check_claims(
            call.db,
            call.request,
            call.submission,
            rules=receiver.rules,
            resolver=call.resolve,
            grant_verifier=call.grants,
        )
        assert (missing.verdict, missing.status, missing.reason) == (
            "hold",
            "pending",
            "authority",
        )
        unverified = c.check_claims(
            call.db,
            call.request,
            call.submission,
            rules=receiver.rules,
            resolver=call.resolve,
            verifier=call,
        )
        assert unverified.verdict == "hold" and not unverified.proof


def test_missing_lineage_and_late_clock_cannot_supply_a_proof() -> None:
    step, receiver = recipe("02.g.both-live")
    with prepared(step, receiver) as call:
        source, second = call.batch.records
        call.batch = replace(
            call.batch,
            records=(
                replace(source, lineage=replace(source.lineage, complete=False)),
                second,
            ),
        )
        absent = call.check()
        assert absent.verdict == "report" and not absent.proof
        assert absent.decisions[0].reason == "unproven" and absent.decisions[1].proof
        call.batch = replace(
            call.batch,
            records=(
                replace(source, lineage=replace(source.lineage, expires_ns=10**9)),
                second,
            ),
        )
        assert call.check().proof
        call.request = replace(
            call.request,
            publication=c.PublicationRequest(
                zone="UTC", event_id=digest("publication")[:32]
            ),
        )
        publish = publication.publication_stamp

        def delayed(**args: Any) -> publication.PublicationStamp:
            receiver.timer.set(10**9)
            return publish(**args)

        with patch.object(publication, "publication_stamp", delayed):
            expired = call.check()
        assert (
            expired.reason == "expired"
            and expired.decisions[1].proof
            and not expired.proof
        )


def test_final_read_cannot_drop_or_reorder_a_view() -> None:
    step, receiver = recipe("02.g.both-live")
    with prepared(step, receiver) as call:
        original = call.db.check_many
        assert call.check().proof
        for defect, reason in (("loss", "incomplete"), ("order", "unbound")):

            def disturbed(versions: c.Pins) -> tuple[d.View, ...]:
                views = original(versions)
                if call.submission.rows[0].pin in versions:
                    return views[:-1] if defect == "loss" else views[::-1]
                return views

            with patch.object(call.db, "check_many", disturbed):
                result = call.check()
            assert (result.verdict, result.reason, result.statement, result.proof) == (
                "hold",
                reason,
                None,
                None,
            )


def test_one_batch_rejects_duplicate_or_unexpected_references() -> None:
    step, receiver = recipe("02.g.both-live")
    with prepared(step, receiver) as call:
        batch = call.batch
        first, second = batch.records
        for records in (
            (first, first, second),
            (first,),
            (
                first,
                second,
                replace(first, source=replace(first.source, record=digest("new"))),
            ),
        ):
            call.batch = replace(batch, records=records)
            # Inject a resolver fault after the calibrated source selection.
            actual = c.check_claims(
                call.db,
                call.request,
                call.submission,
                rules=receiver.rules,
                resolver=lambda _request, _refs: call.batch,
                verifier=call,
                grant_verifier=call.grants,
            )
            assert (actual.verdict, actual.reason, actual.proof) == (
                "hold",
                "authority",
                None,
            )


def test_omitting_a_required_release_row_and_effect_never_shortens_the_plan() -> None:
    step, receiver = recipe("02.g.both-live")
    step["boundary"] = "release"
    with prepared(step, receiver) as call:
        assert call.check().proof
        kept = call.submission.rows[:1]
        call.submission = replace(call.submission, rows=kept)
        call.batch = replace(call.batch, records=call.batch.records[:1])
        result = call.check()
        assert result.reason == "implied-promotion" and not result.proof
        assert result.missing == call.request.required[1:]
        assert result.decisions[0].proof


def assert_refusal(
    answer: c.ClaimResult,
    status: str,
    reason: str | None,
    remedy: str | None,
) -> None:
    (row,) = answer.decisions
    print(
        "producer requires",
        status,
        reason,
        remedy,
        "received",
        answer.verdict,
        answer.status,
        answer.reason,
        answer.remedy,
    )
    assert (answer.verdict, answer.status, answer.reason) == ("hold", status, reason)
    assert (row.verdict, row.status, row.reason) == ("hold", status, reason)
    assert answer.remedy and answer.remedy == row.remedy
    if remedy is not None:
        assert answer.remedy == remedy
    assert not row.proof and not answer.proof and answer.statement is None


@pytest.mark.parametrize("dated", [False, True])
@pytest.mark.parametrize("auth", ["false", "unproven", "grant"])
def test_foreign_hold_on_current_or_historical_read(dated: bool, auth: str) -> None:
    steps = reads.steps(cases_for(4))
    steps[0]["production"] = False
    with reads.source("example", steps) as src:
        req, items, verifier = reads.issued(src)
        db = src.trial.store
        good = freshness.check_freshness(
            db,
            req,
            lambda _: items,
            verifier=src.trial.verifier,
            freshness_verifier=verifier,
        )
        assert good.verdict == "allow"
        src.plan["authentication"] = auth
        read = freshness.report_freshness if dated else freshness.check_freshness
        issued = read(
            db,
            req,
            lambda _: items,
            verifier=None if auth == "grant" else src.trial.verifier,
            freshness_verifier=verifier,
        )
        assert issued.verdict == "hold"
        assert issued.status == ("pending" if auth == "unproven" else "invalid")
        if auth == "grant":
            assert issued.remedy
        with issued_claim(
            (req, issued),
            "live",
            at=src.trial.clock.now_ns(),
            store=db,
            expected=(req, good),
        ) as (step, receiver):
            with prepared(step, receiver) as call:
                answer = call.check()
        assert_refusal(
            answer, issued.status, issued.reason, issued.remedy or "verify_reading"
        )


@pytest.mark.parametrize("auth", [False, None])
def test_foreign_hold_preserves_calibration_action(auth: bool | None) -> None:
    fixture = repairs.recipe(cases_for(5), repairs.PAIR)
    case = repairs.prepare(fixture)
    good = case.evaluate()
    assert good.verdict == "allow"
    fixture["verifier"] = auth
    refused = repairs.prepare(fixture)
    bad = refused.evaluate()
    assert bad.verdict == "hold" and bad.next_step and refused.plan == case.plan
    with issued_claim(
        (refused.plan, bad),
        "checked",
        expected=(case.plan, good),
        at=suites.USE_S * 10**9,
    ) as (step, receiver):
        with prepared(step, receiver) as call:
            answer = call.check()
    assert_refusal(
        answer, "pending" if bad.pending else "invalid", bad.reason, bad.next_step
    )


def test_foreign_hold_preserves_unproven_coverage() -> None:
    fixture = suites.sample()
    fixture["verifier"] = None
    outcome = suites.decide(fixture)
    assert (
        outcome.binding and outcome.status == "pending" and outcome.reason == "unproven"
    )
    with issued_claim(
        (outcome.binding, outcome), "checked", at=suites.USE_S * 10**9
    ) as (step, receiver):
        with prepared(step, receiver) as call:
            answer = call.check()
    assert_refusal(answer, "pending", outcome.reason, "supply_coverage")


def test_foreign_hold_after_operator_assignment_is_withdrawn(tmp_path: Path) -> None:
    req, suite, journey_result = journey_pair(tmp_path)
    assert journey_result.proof
    db = primary.store(tmp_path, req.plan.suite.scope.ref.key.project)
    judgment = db.check_current(journey_result.proof.judgment.pin).record
    assert isinstance(judgment, d.Observation)
    slot = req.plan.operator_slot
    db.invalidate(
        slot.ref,
        "intervening_change",
        expected_revision=slot.revision,
        event_id=digest("operator-left")[:32],
        sequence=slot.revision + 1,
        provenance=grants.PERSON,
    )
    assert db.check_current(slot).status == "invalidated"
    with issued_claim(
        (req, suite, journey_result),
        "checked",
        store=db,
        at=clock.parse_utc_stamp(judgment.observed_at),
    ) as (step, receiver):
        with prepared(step, receiver) as call:
            answer = call.check()
    assert_refusal(answer, "invalid", "old-lead", "verify_assignment")


def leftovers_pair(
    stack: ExitStack, data: Facts
) -> tuple[d.DecisionStore, leftovers.Inventory, leftovers.LeftoversResult]:
    trial = sweeps.Handoffs(stack)({"repositories": [sweeps.PUBLISHED], **data})
    request, snapshot, issuer = sweeps._receipts(trial)  # pyright: ignore[reportPrivateUsage] -- reuse the real producer fixture
    db = trial.setup.store
    answer = leftovers.check_leftovers(
        db, request, snapshot, verifier=issuer, coverage_verifier=issuer
    )
    return db, issuer.inventory, answer


@pytest.mark.parametrize("mode", ["integrity", "work", "report", "whole"])
def test_foreign_hold_classification_on_leftovers(
    lifetime: ExitStack, mode: str
) -> None:
    data: Facts = {"purpose": "release", "dead_references": ["old"]}
    if mode == "integrity":
        data["keep_capture"] = "malformed"
    elif mode == "whole":
        data["snapshot_verifier"] = False
    elif mode == "report":
        data["purpose"] = "partial"
    db, inv, result = leftovers_pair(lifetime, data)
    assert result.verdict == ("report" if mode == "report" else "hold")
    assert result.hold_kind == {"report": None, "whole": "integrity"}.get(mode, mode)
    with issued_claim(
        (inv, result), "reviewed", store=db, at=clock.parse_utc_stamp(inv.observed_at)
    ) as (step, receiver):
        with prepared(step, receiver) as call:
            answer = call.check()
    assert_refusal(
        answer,
        "invalid" if result.hold_kind == "integrity" else "pending",
        result.reason or "leftovers",
        result.remedy
        or {"report": "run_full_leftovers_check", "work": "resolve_open_items"}.get(
            mode, "verify_leftovers_evidence"
        ),
    )


@pytest.mark.parametrize("mode", ["keep", "assignment", "open", "optional_failure"])
def test_accepted_release_never_represents_clean_or_passing(
    lifetime: ExitStack, mode: str
) -> None:
    data: Facts
    if mode == "keep":
        data = sweeps.sample("07.g.valid-keep")
        data["keep"]["expires"] = 20
    else:
        data = sweeps.sample("07.g.authorized-assignment")
        data["follow_up"]["expires"] = 20
        if mode == "open":
            data["finding"]["claim_status"] = "supported"
        if mode == "optional_failure":
            data = {
                "suite": {
                    "required_gate": False,
                    "required": ["first"],
                    "attempts": [["first", "failed"]],
                    "exit": 1,
                },
                "follow_up": {**data["follow_up"], "item": "first"},
            }
    data.update(purpose="release", repositories=[sweeps.PUBLISHED])
    db, inv, result = leftovers_pair(lifetime, data)
    assert result.verdict == "allow" and result.release_cleared and not result.clean
    assert result.keeps or (result.outstanding and result.assignments)
    if mode == "optional_failure":
        assert result.coverage_results[0][1].verdict == "hold"
    at = clock.read_ns(clock=db.clock)
    actual = supplied((inv, result), "reviewed", store=db, at=at)
    print(
        "accepted",
        mode,
        "clean",
        result.clean,
        "received",
        actual.decision,
        actual.statement,
    )
    words = "1 process keeps running" if mode == "keep" else "1 known item stays open"
    assert actual.decision == ALLOW
    assert (
        actual.statement
        == f"Search, revision 42. {words} until 1970-01-01 at 00:00:20 UTC."
    )
    if mode == "assignment":
        with issued_claim((inv, result), "reviewed", store=db, at=at) as (
            step,
            receiver,
        ):
            step["statement"] = "Search, revision 42. Nothing left over."
            overclaim = decision(step, receiver)
        assert overclaim.decision == ("hold", "implied-promotion", "invalid")
        assert overclaim.statement is None and not overclaim.proof
    expired = supplied((inv, result), "reviewed", store=db, at=20 * 10**9)
    assert expired.decision == ("hold", "expired", "invalid") and not expired.statement

    if inv.decisions:
        (finding,) = inv.decisions
        db.invalidate(
            finding.pin.ref,
            "wrong_revision",
            expected_revision=finding.pin.revision,
            event_id=digest("changed-finding")[:32],
            sequence=2,
            provenance=primary.RECORDER,
        )
        stale = supplied((inv, result), "reviewed", store=db, at=at)
        assert not stale.proof and not stale.statement and stale.decision[0] == "hold"


@pytest.mark.parametrize("initial", ["failed", "xpass"])
def test_release_distinguishes_assigned_xpass_from_hidden_failure(
    lifetime: ExitStack, initial: str
) -> None:
    follow_up = sweeps.sample("07.g.authorized-assignment")["follow_up"]
    db, inv, result = leftovers_pair(
        lifetime,
        {
            "purpose": "release",
            "suite": {
                "required_gate": False,
                "required": ["first"],
                "attempts": [["first", initial], ["first", "passed"]],
            },
            "follow_up": {**follow_up, "item": "first", "expires": 20},
        },
    )
    ((_, suite),) = result.coverage_results
    assert suite.status == "complete" and suite.verdict == "hold" and suite.retried
    assert suite.reason == ("retry-hidden" if initial == "failed" else "xpass")
    assert result.assignments and result.outstanding and not result.clean
    assert result.release_cleared == (initial == "xpass")
    with issued_claim(
        (inv, result), "reviewed", store=db, at=clock.read_ns(clock=db.clock)
    ) as (step, receiver):
        with prepared(step, receiver) as call:
            answer = call.check()
    print(
        "optional retry",
        suite.reason,
        result.verdict,
        result.hold_kind,
        answer.verdict,
        answer.reason,
    )
    if initial == "failed":
        assert result.hold_kind == "integrity"
        assert_refusal(answer, "invalid", "retry-hidden", "verify_leftovers_evidence")
    else:
        assert answer.verdict == "allow"
        assert answer.statement == (
            "Search, revision 42. 1 known item stays open until 1970-01-01 at 00:00:20 UTC."
        )


@pytest.mark.parametrize("reverse", [False, True])
def test_foreign_hold_on_invalid_work_is_visible_in_both_orders(
    lifetime: ExitStack, reverse: bool
) -> None:
    data: Facts = {
        "purpose": "release",
        "dead_references": ["old"],
        "repositories": [sweeps.PUBLISHED],
    }
    trial = sweeps.Handoffs(lifetime)(data)
    request, snapshot, issuer = sweeps._receipts(trial)  # pyright: ignore[reportPrivateUsage] -- reuse the real producer fixture
    db, inv = trial.setup.store, issuer.inventory
    work, integrity = (
        leftovers.check_leftovers(
            db, request, snapshot, verifier=authority, coverage_verifier=issuer
        )
        for authority in (issuer, None)
    )
    assert work.hold_kind == "work" and integrity.hold_kind == "integrity"
    with issued_claim(
        (inv, work), "reviewed", store=db, at=clock.parse_utc_stamp(inv.observed_at)
    ) as (step, receiver):
        step["rows"].append(
            {"target": "billing", "stage": "reviewed", "source": "other"}
        )
        step["sources"]["other"] = {"target": "billing", "stage": "reviewed"}
        with prepared(step, receiver) as call:
            records = list(call.batch.records)
            i = int(reverse)
            records[i] = replace(records[i], issued=(inv, integrity))
            call.batch = replace(call.batch, records=tuple(records))
            answer = call.check()
    assert (
        answer.decisions[i].status == "invalid"
        and answer.decisions[1 - i].status == "pending"
    )
    assert (answer.status, answer.reason, answer.remedy) == (
        "invalid",
        integrity.reason,
        answer.decisions[i].remedy,
    )
    assert answer.verdict == "hold" and not answer.proof and not answer.statement


def test_foreign_hold_when_a_new_waiver_expires_after_release_check(
    lifetime: ExitStack,
) -> None:
    data = sweeps.sample("07.r.skip")
    data["suite"].update(
        required_gate=False,
        required=["first"],
        optional=["second"],
        alternate="first",
        expires=11,
    )
    data.update(purpose="release", repositories=[sweeps.PUBLISHED])
    db, inv, result = leftovers_pair(lifetime, data)
    assert result.verdict == "allow" and result.release_cleared and result.exceptions
    assert (
        supplied((inv, result), "reviewed", store=db, at=10 * 10**9).decision == ALLOW
    )
    expired = supplied((inv, result), "reviewed", store=db, at=11 * 10**9)
    assert expired.decision == ("hold", "expired", "invalid") and not expired.statement


def release_sweep(
    handoff: sweeps.Handoffs,
    revision: str,
    items: tuple[int, ...],
    keeps: tuple[int, ...],
) -> tuple[leftovers.Inventory, leftovers.LeftoversResult]:
    """Seal the receiver's inputs before the real 3D call, including unsorted dates."""
    sample = sweeps.sample("07.g.valid-keep")
    data: Facts = {
        "purpose": "release",
        "repositories": [sweeps.PUBLISHED],
        "dead_references": [f"item-{i}" for i in range(len(items))],
        "other_processes": [
            {**sample["process"], "pid": 41 + i} for i in range(len(keeps))
        ],
        "other_keeps": [
            {
                **sample["keep"],
                "pid": 41 + i,
                "selector": f"worker-{i}",
                "expires": expiry,
            }
            for i, expiry in enumerate(keeps)
        ],
    }
    if items:
        data["follow_up"] = {
            **sweeps.sample("07.g.authorized-assignment")["follow_up"],
            "item": "item-0",
        }
    trial = handoff(data)
    request, snapshot, issuer = sweeps._receipts(trial)  # pyright: ignore[reportPrivateUsage] -- 3D producer fixture
    request = replace(request, artifact=digest(revision))
    issuer.inventory = replace(issuer.inventory, request=request)
    if items:
        assignments = tuple(
            replace(
                snapshot.capture.assignments[0],
                item=digest(f"item-{i}"),
                expires=clock.utc_stamp(expiry * 10**9),
            )
            for i, expiry in enumerate(items)
        )
        snapshot = replace(
            snapshot, capture=replace(snapshot.capture, assignments=assignments)
        )
        issuer.sealed = snapshot
    result = leftovers.check_leftovers(
        trial.setup.store, request, snapshot, verifier=issuer, coverage_verifier=issuer
    )
    assert result.release_cleared, (result.reason, result.issues)
    assert result.clean == (not items and not keeps)
    return issuer.inventory, result


@pytest.mark.parametrize(
    ("items", "keeps", "expected"),
    [
        ((), (), "Nothing left over."),
        (
            (60,),
            (30,),
            "1 known item stays open until 1969-12-31 at 16:01 PST and 1 process keeps running until 1969-12-31 at 16:00:30 PST.",
        ),
        (
            (50, 20, 40),
            (45, 25),
            "3 known items stay open, the first until 1969-12-31 at 16:00:20 PST and 2 processes keep running, the first until 1969-12-31 at 16:00:25 PST.",
        ),
    ],
)
def test_sweep_words_are_not_a_review(
    lifetime: ExitStack, items: tuple[int, ...], keeps: tuple[int, ...], expected: str
) -> None:
    handoff = sweeps.Handoffs(lifetime)
    pair = release_sweep(handoff, "r42", items, keeps)
    db = handoff.projects["acme"].store
    with issued_claim(pair, "reviewed", store=db, at=10 * 10**9) as (step, receiver):
        receiver.zone = "America/Los_Angeles"
        out = decision(step, receiver)
    print("sweep alone", out.decision, out.statement)
    assert out.decision == ALLOW
    assert out.statement == f"Search, revision 42. {expected}"
    with issued_claim(pair, "reviewed", store=db, at=10 * 10**9) as (step, receiver):
        step["statement"] = "Search, revision 42. Reviewed."
        refused = decision(step, receiver)
    assert refused.decision == ("hold", "implied-promotion", "invalid")


def release_with_two_sweeps(
    lifetime: ExitStack,
    *,
    mixed: bool = False,
    reviewed: bool = True,
    shared: bool = False,
    first_dates: tuple[int, ...] = (),
    second_dates: tuple[int, ...] = (20, 30),
) -> c.ClaimResult:
    from .test_stages import direct_trial

    handoff = sweeps.Handoffs(lifetime)
    revision = "r43" if shared else "r44"
    first_pair = release_sweep(handoff, "r43", first_dates[:1], first_dates[1:])
    second_pair = release_sweep(handoff, revision, second_dates[:1], second_dates[1:])
    db = handoff.projects["acme"].store
    rows = [
        {"stage": "reviewed", "target": "search", "revision": rev, "source": name}
        for rev, name in (("r42", "review"), ("r43", "first"), (revision, "second"))
    ]
    step: Facts = {
        "boundary": "release",
        "text": "Release evidence.",
        "rows": rows,
        "sources": {
            r["source"]: {**r, "observed_at": first_pair[0].observed_at} for r in rows
        },
    }
    trial = report_context(db, (digest("search"),), first_pair[0].request.leadership)
    ctx = direct_trial(
        cast(grants.ScopeFixture[scope.LeadScopeRequest], trial), "release"
    )
    receiver = Receiver(
        context=ctx,
        store=db,
        timer=ctx.clock,
        after_resolution_ns=10 * 10**9,
        revisions={digest(f"r{i}"): f"revision {i}" for i in (42, 43, 44)},
    )
    with prepared(step, receiver) as call:
        call.request = replace(call.request, promote=call.request.required)
        review, first, second = call.batch.records
        first = replace(
            first,
            issued=first_pair,
            lineage=replace(first.lineage, issuer="leftovers", reviewed=reviewed),
        )
        second = replace(
            second,
            issued=second_pair,
            lineage=replace(second.lineage, issuer="leftovers", reviewed=reviewed),
        )
        if mixed:
            original, sweep, other = call.request.plan
            extra = replace(original.uses[0], evidence=sweep.uses[0].evidence)
            review = replace(review, uses=(*review.uses, (sweep.key, extra)))
            combined = replace(sweep, uses=(*sweep.uses, extra))
            call.request = replace(call.request, plan=(original, combined, other))
        call.batch = replace(call.batch, records=(review, first, second))
        return call.check()


@pytest.mark.parametrize(
    ("mixed", "reviewed"), [(False, True), (False, False), (True, True)]
)
def test_one_review_and_two_sweeps_in_the_release(
    lifetime: ExitStack, mixed: bool, reviewed: bool
) -> None:
    answer = release_with_two_sweeps(lifetime, mixed=mixed, reviewed=reviewed)
    print("one review, two sweeps", answer.verdict, answer.reason, answer.statement)
    if mixed:
        assert (answer.status, answer.reason, answer.remedy) == (
            "invalid",
            "split-review-and-sweep",
            "split_claims",
        )
        assert not answer.proof and not answer.statement
    else:
        assert answer.verdict == "allow" and answer.proof
        assert answer.statement == (
            "Search, revision 42. Reviewed. At revision 43, nothing left over. "
            "At revision 44, 1 known item stays open until 1970-01-01 at 00:00:20 UTC "
            "and 1 process keeps running until 1970-01-01 at 00:00:30 UTC."
        )


@pytest.mark.parametrize(
    ("items", "keeps", "when"), [((), (), 100), ((20,), (), 20), ((), (21,), 21)]
)
def test_sweep_expiry_action(
    lifetime: ExitStack, items: tuple[int, ...], keeps: tuple[int, ...], when: int
) -> None:
    handoff = sweeps.Handoffs(lifetime)
    pair = release_sweep(handoff, "r42", items, keeps)
    db = handoff.projects["acme"].store
    with issued_claim(pair, "reviewed", store=db, at=when * 10**9) as (step, receiver):
        with prepared(step, receiver) as call:
            answer = call.check()
    assert_refusal(answer, "invalid", "expired", "run_full_leftovers_check")


def test_scope_ended_is_the_shared_pinned_function() -> None:
    from harness_core.checks import pinned

    assert c.scope_ended is pinned.scope_ended


def test_scope_ended_distinguishes_renewal_from_withdrawal(tmp_path: Path) -> None:
    db = primary.store(tmp_path)
    timer = cast(clock.ManualClock, db.clock)
    short = replace(primary.SCOPE, expires=clock.utc_stamp(10**9))
    pin = db.append(primary.event("grant", short), expected_revision=0).version
    other = db.append(primary.event("other", short), expected_revision=0).version
    live = db.check_current(pin)
    timer.set(10**9)
    expired = db.check_current(pin)
    newer = db.append(primary.event("grant", generation=2), expected_revision=1).version
    renewed, current = db.check_many((pin, newer))
    grants.withdraw(db, newer)
    withdrawn = db.check_many((pin, newer))
    print(
        "renewal and withdrawal",
        [v.invalidation for v in (live, expired, renewed, current, *withdrawn)],
    )
    assert not c.scope_ended(pin, live)
    assert c.scope_ended(pin, expired)
    assert c.scope_ended(pin, renewed)
    assert not c.scope_ended(pin, replace(renewed, fate=None))
    assert not c.scope_ended(pin, replace(renewed, fate=current.fate))
    assert not c.scope_ended(other, renewed)
    assert not c.scope_ended(
        pin, replace(renewed, status="gap", gaps=("incomplete_history",))
    )
    assert not c.scope_ended(newer, current)
    assert not c.scope_ended(pin, withdrawn[0])
    assert not c.scope_ended(newer, withdrawn[1])
    assert not c.scope_ended(pin, d.View("missing"))


def test_scope_ended_uses_the_bound_parent_from_the_same_snapshot(
    tmp_path: Path,
) -> None:
    db = primary.store(tmp_path)
    old = db.append(primary.event("grant"), expected_revision=0).version
    reading = db.append(
        primary.event("dispatch", primary.observation(old, "test")), expected_revision=0
    ).version
    new = db.append(primary.event("grant", generation=2), expected_revision=1).version

    def parent() -> d.PinFate:
        view = db.check_current(reading)
        assert not view.gaps and view.fate and view.fate.pin == reading
        (grant,) = view.fate.parents
        return grant

    prior = parent()
    assert c.scope_ended(old, prior)
    assert not c.scope_ended(new, prior)
    grants.withdraw(db, new)
    db.append(
        replace(primary.event("grant", generation=3), sequence=4), expected_revision=3
    )
    assert not c.scope_ended(old, parent())


def test_incomplete_use_cannot_hide_a_withdrawn_writer() -> None:
    step, receiver = recipe("02.r.review-as-live")
    with prepared(step, receiver) as call:
        (item,) = call.batch.records
        call.batch = replace(
            call.batch,
            records=(replace(item, lineage=replace(item.lineage, complete=False)),),
        )
        grants.withdraw(call.db, call.request.plan[0].key.scope)
        result = call.check()
        assert (result.verdict, result.reason) == ("hold", "revoked")
        assert not result.statement and not result.proof


@pytest.mark.parametrize(
    "damage", ["padding", "gap", "source-gap", "wrong-stage", "absent"]
)
def test_scope_expiry_only_excuses_missing_proof(damage: str) -> None:
    step, receiver = recipe("02.r.review-as-live")
    receiver.after_resolution_ns = 10**9
    step["boundary"] = "status"
    if damage != "padding":
        step["sources"]["review"].update(
            scope_expires=clock.utc_stamp(10**9), observed_at=clock.utc_stamp(0)
        )
    with prepared(step, receiver) as call:
        (row,) = call.submission.rows
        (source,) = call.batch.records
        scope_to_check = row.key.scope
        if damage == "padding":
            unrelated = call.db.append(
                primary.event(
                    "unrelated",
                    replace(primary.SCOPE, expires=clock.utc_stamp(10**9)),
                    project=call.db.project,
                ),
                expected_revision=0,
            ).version
            scope_to_check = unrelated
            call.submission = replace(
                call.submission,
                rows=(replace(row, dependencies=(*row.dependencies, unrelated)),),
            )
        if damage == "absent":
            call.batch = replace(call.batch, records=(), missing=(source.source,))
        read = call.db.check_many

        def snapshot(versions: c.Pins) -> tuple[d.View, ...]:
            affected = {"gap": row.pin, "source-gap": source.source.pin}.get(damage)
            return tuple(
                d.View("gap", gaps=("incomplete_history",)) if pin == affected else view
                for pin, view in zip(versions, read(versions), strict=True)
            )

        with patch.object(call.db, "check_many", new=snapshot):
            answer = call.check()
        assert c.scope_ended(scope_to_check, call.db.check_current(scope_to_check))
        (decision,) = answer.decisions
        if damage == "absent":
            assert (answer.verdict, decision.reason) == ("report", "unproven")
        else:
            expected = {"padding": "wrong-proof", "wrong-stage": "review-as-live"}.get(
                damage, "incomplete_history"
            )
            assert (answer.verdict, answer.reason, decision.reason) == (
                "hold",
                expected,
                expected,
            )
            assert not answer.statement and not answer.proof
            if "gap" in damage:
                assert (
                    decision.remedy
                    == answer.remedy
                    == d.GAP_REMEDIES["incomplete_history"]
                )


def test_partition_local_row_refusals() -> None:
    # Follow the local calls, including a helper introduced in a later change.
    # Issued refusals always keep their producer's status, reason and remedy.
    tree = ast.parse(Path(c.__file__).read_text())
    functions = {f.name: f for f in tree.body if isinstance(f, ast.FunctionDef)}
    todo, seen = ["_row"], set[str]()
    reasons: set[str] = set()
    while todo:
        fn = todo.pop()
        if fn in seen:
            continue
        seen.add(fn)
        for node in ast.walk(functions[fn]):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            name = node.func.id
            if name in functions:
                todo.append(name)
            if fn != "_require" and name in ("_require", "_Hold"):
                index = int(name == "_require")
                if len(node.args) <= index:
                    reasons.add("wrong-proof")
                else:
                    reasons.add(ast.unparse(node.args[index]).strip("'"))
    missing = {"empty", "missing", "unproven"}
    holds = {
        "watch",
        "revoked",
        "expired",
        "stale",
        "leadership",
        "rollback-stale",
        "view.gaps[0]",
        "wrong-proof",
        "failed",
        "review-as-live",
    }
    assert reasons == missing | holds
    assert c._MISSING_PROOF == missing  # pyright: ignore[reportPrivateUsage] -- partition internal refusal reasons


@pytest.mark.parametrize("history", ["expired", "renewed", "reissued", "delegated"])
def test_carried_reading_retains_its_separate_assignment(history: str) -> None:
    step = carried_result()
    step["sources"]["receipt"].update(
        renewed=history != "expired",
        reissued=history == "reissued",
        delegated=history == "delegated",
    )
    with prepared(step, Receiver(after_resolution_ns=2 * 10**9)) as call:
        (item,) = call.batch.records
        recording = item.lineage.recording
        assert recording
        original = call.db.check_current(recording.pin).record
        assert (
            isinstance(original, d.Observation)
            and original.parent
            == recording.original_scope
            != item.uses[0][1].origin.scope
        )
        with patch.object(call.db, "check_many", wraps=call.db.check_many) as snapshots:
            actual = call.check()
        prior = call.db.check_current(original.parent)
        final = snapshots.call_args.args[0]
        assert (
            original.parent in final
            and recording.pin in final
            and item.source.pin in final
        )
        assert prior.fate and prior.version
        assert (prior.version != original.parent) == (history != "expired")
        if history != "reissued":
            assert c.scope_ended(original.parent, prior)
            assert actual.verdict == "allow" and actual.proof
            (decision,) = actual.decisions
            assert decision.proof and recording.pin in decision.proof.dependencies
            if history == "delegated":
                (parent,) = prior.fate.parents
                assert parent.pin not in final
                grants.withdraw(call.db, parent.pin)
            else:
                grants.withdraw(call.db, prior.version)
            actual = call.check()
        broken, reading = call.db.check_many((original.parent, recording.pin))
        assert (
            broken.fate
            and broken.fate.interruption
            and broken.fate.interruption.cause == "withdrawn"
        )
        assert not c.scope_ended(original.parent, broken)
        assert reading.fate and reading.fate.interruption == broken.fate.interruption
        if history == "delegated":
            assert broken.fate.first and broken.fate.first.cause == "replaced"
            assert broken.fate.dependency == broken.fate.interruption
        if history in ("reissued", "delegated"):
            assert (
                broken.version
                and call.db.check_current(broken.version).status == "current"
            )
        assert (actual.verdict, actual.reason, actual.status) == (
            "hold",
            "revoked",
            "invalid",
        )
        assert not actual.proof and not actual.statement


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_interrupted_recording_precedes_missing_lineage(
    failed: bool, complete: bool
) -> None:
    step = carried_result()
    step["sources"]["receipt"].update(
        renewed=True, reissued=not failed, failed_between=failed
    )
    with prepared(step, Receiver(after_resolution_ns=2 * 10**9)) as call:
        (item,) = call.batch.records
        call.batch = replace(
            call.batch,
            records=(replace(item, lineage=replace(item.lineage, complete=complete)),),
        )
        answer = call.check()
        (row,) = answer.decisions
        reason = "failed" if failed else "revoked"
        assert (answer.verdict, answer.status, answer.reason, row.reason) == (
            "hold",
            "invalid",
            reason,
            reason,
        )
        assert not answer.proof and not answer.statement


@pytest.mark.parametrize("damage", ["missing", "other-pin", "event", "parent", "grant"])
def test_carry_requires_the_exact_original_and_parent_proofs(damage: str) -> None:
    step = carried_result()
    step["sources"]["receipt"]["renewed"] = True
    with prepared(step, Receiver(after_resolution_ns=2 * 10**9)) as call:
        (item,) = call.batch.records
        recording = item.lineage.recording
        assert recording
        read = call.db.check_many

        def snapshot(versions: c.Pins) -> tuple[d.View, ...]:
            results = list(read(versions))
            if recording.pin in versions:
                i = versions.index(recording.pin)
                grant = versions.index(recording.original_scope)
                view = results[i]
                fate = view.fate
                assert fate
                if damage == "missing":
                    results[i] = replace(view, fate=None)
                elif damage == "other-pin":
                    results[i] = replace(
                        view, fate=results[versions.index(item.source.pin)].fate
                    )
                elif damage == "event":
                    results[i] = replace(
                        view,
                        fate=replace(
                            fate,
                            original=replace(
                                fate.original, event_id=digest("wrong-event")[:32]
                            ),
                        ),
                    )
                elif damage == "parent":
                    results[i] = replace(view, fate=replace(fate, parents=()))
                else:
                    results[grant] = replace(results[grant], fate=None)
            return tuple(results)

        with patch.object(call.db, "check_many", new=snapshot):
            actual = call.check()
        assert actual.verdict == "hold" and not actual.proof and not actual.statement
        assert actual.reason == "wrong-proof"


@pytest.mark.parametrize("damage", ["prior_runtime", "new_runtime", "prior_content"])
def test_carried_observations_must_match_the_recording(damage: str) -> None:
    step = carried_result()
    step["sources"]["receipt"][damage] = digest("other")
    answer = decision(step, Receiver(after_resolution_ns=2 * 10**9))
    assert answer.decision == ("hold", "wrong-proof", "invalid") and not answer.proof


@pytest.mark.parametrize("change", ["same", "release", "policy"])
def test_open_work_is_accepted_for_only_one_release_and_policy(
    lifetime: ExitStack, change: str
) -> None:
    from .test_stages import direct_trial

    handoff = sweeps.Handoffs(lifetime)
    pair = release_sweep(handoff, "r42", (20,), (30,))
    inventory, result = pair
    assert result.assignments and result.keeps and result.release_cleared
    db = handoff.projects["acme"].store
    release = digest("next") if change == "release" else inventory.request.release_id
    policy = inventory.approved.policy_version + int(change == "policy")
    with (
        patch.object(grants, "RELEASE", release),
        issued_claim(pair, "reviewed", store=db, at=10 * 10**9) as (step, receiver),
    ):
        trial = cast(
            ScopeFixture[scope.LeadScopeRequest],
            report_context(db, (digest("search"),), inventory.request.leadership),
        )
        request = replace(
            trial.request,
            policy_version=policy,
            approved=replace(trial.request.approved, policy_version=policy),
        )
        receiver.context = direct_trial(replace(trial, request=request), "release")
        step.update(boundary="release", promote=step["rows"])
        with prepared(step, receiver) as call:
            assert (call.request.release_id, call.request.policy_version) == (
                release,
                policy,
            )
            answer = call.check()
    (row,) = answer.decisions
    if change == "same":
        assert answer.proof and row.proof
    else:
        assert (answer.verdict, answer.reason, row.reason) == (
            "hold",
            "wrong-proof",
            "wrong-proof",
        )
        assert not row.proof and not answer.proof


@pytest.mark.parametrize(
    ("first", "second", "total"),
    [
        ((), (), 0),
        ((), (20, 30), 1),
        ((20, 30), (), 1),
        ((20, 30), (20, 30), 2),
        ((28, 30), (20, 39), 2),
    ],
)
def test_shared_artifact_reports_all_sweeps_once(
    lifetime: ExitStack, first: tuple[int, ...], second: tuple[int, ...], total: int
) -> None:
    answer = release_with_two_sweeps(
        lifetime, shared=True, first_dates=first, second_dates=second
    )
    assert answer.proof and len(answer.proof.claims) == 3
    expected = [
        "nothing left over.",
        "1 known item stays open until 1970-01-01 at 00:00:20 UTC and 1 process keeps running until 1970-01-01 at 00:00:30 UTC.",
        "2 known items stay open, the first until 1970-01-01 at 00:00:20 UTC and 2 processes keep running, the first until 1970-01-01 at 00:00:30 UTC.",
    ]
    assert (
        answer.statement
        == "Search, revision 42. Reviewed. At revision 43, " + expected[total]
    )


@pytest.mark.parametrize("size", [1, 100, 1000])
def test_shared_freshness_pair_costs_one_pass_per_batch(size: int) -> None:
    with reads.source("example", reads.steps(cases_for(4))) as src:
        trial = src.trial
        receipts: list[freshness.ReadReceipt] = []
        query, _ = reads.facts(src.request, src.inventory, src.plan, src.sample)
        with (
            patch.object(storage_files, "_sync", walks.skip_fixture_sync),
        ):
            for i in range(size):
                plan = {**src.plan, "source": f"replica-{i}"}
                sample = {**src.sample, "source": f"replica-{i}"}
                _, reading = reads.facts(src.request, src.inventory, plan, sample)
                pin = reads.record(src.request, src.inventory, trial, plan, sample, 1)
                receipts.append(freshness.ReadReceipt(pin, reading))
        items = tuple(receipts)
        request = replace(query, expected=tuple(row.reading.spec for row in items))
        auth = reads.VerifiedSource(src, request, items)
        live = freshness.check_freshness(
            trial.store,
            request,
            lambda _: items,
            verifier=trial.verifier,
            freshness_verifier=auth,
        )
        dated = freshness.report_freshness(
            trial.store,
            request,
            lambda _: items,
            verifier=trial.verifier,
            freshness_verifier=auth,
        )
        assert live.verdict == "allow" and len(live.receipts) == size
        assert dated.verdict == "report" and len(dated.entries) == size
        now = trial.clock.now_ns()
        with issued_claim((request, live), "live", at=now, store=trial.store) as (
            step,
            receiver,
        ):
            step["rows"] = [
                {"target": "search", "stage": "live", "source": str(i)}
                for i in range(size)
            ]
            step["sources"] = {
                str(i): {**step["rows"][i], "pin": item.pin}
                for i, item in enumerate(items)
            }
            with prepared(step, receiver) as call:
                costs: list[int] = []
                for issued in (live, dated):
                    # Separate tuple wrappers around the same immutable pair.
                    call.batch = replace(
                        call.batch,
                        records=tuple(
                            replace(r, issued=(request, issued))
                            for r in call.batch.records
                        ),
                    )
                    counts: Counter[str] = Counter()
                    original_hash = freshness.ReadSpec.__hash__
                    original_key = freshness.ReadSpec.key

                    def count_hash(spec: freshness.ReadSpec) -> int:
                        counts["spec hash"] += 1
                        return original_hash(spec)

                    def count_key(spec: freshness.ReadSpec) -> object:
                        counts["selection key"] += 1
                        return original_key.__get__(spec)

                    with (
                        patch.object(freshness.ReadSpec, "__hash__", count_hash),
                        patch.object(freshness.ReadSpec, "key", property(count_key)),
                        patch.object(
                            trial.store, "check_many", wraps=trial.store.check_many
                        ) as snapshots,
                    ):
                        start = time.process_time_ns()
                        result = call.check()
                        elapsed = time.process_time_ns() - start
                    if issued is live:
                        receiver.resolved_at.clear()
                        receiver.timer.set(now - 1)
                    print(
                        "Shared 3A",
                        issued.verdict,
                        size,
                        dict(counts),
                        "snapshots",
                        snapshots.call_count,
                        "CPU ns",
                        elapsed,
                    )
                    assert (result.verdict, len(result.decisions)) == (
                        issued.verdict,
                        size,
                    )
                    assert snapshots.call_count == 2
                    costs.append(counts.total())
                assert all(0 < n <= 4 * size for n in costs)


@pytest.mark.parametrize("damage", ["binding", "expired"])
def test_shared_pair_retains_individual_bindings_and_common_refusals(
    lifetime: ExitStack, damage: str
) -> None:
    req, result, db = current_read(False, lifetime)
    end = clock.parse_utc_stamp(req.window.end)
    with issued_claim(
        (req, result), "live", store=db, at=end - int(damage == "binding")
    ) as (step, receiver):
        step["rows"] *= 2
        with prepared(step, receiver) as call:
            first, second = call.request.plan
            if damage == "binding":
                other = replace(second.uses[0], environment=digest("other"))
                call.request = replace(
                    call.request, plan=(first, replace(second, uses=(other,)))
                )
                (record,) = call.batch.records
                changed = replace(record, uses=(record.uses[0], (second.key, other)))
                call.batch = replace(call.batch, records=(changed,))
            answer = call.check()
            good, bad = answer.decisions
            assert answer.verdict == "hold" and not answer.proof
            if damage == "binding":
                assert good.proof and bad.reason == "wrong-proof" and not bad.proof
            else:
                assert (
                    good.reason == bad.reason == "expired"
                    and not good.proof
                    and not bad.proof
                )


def history_claim(
    db: d.DecisionStore,
    name: str,
    parents: c.Pins,
    *,
    gap: bool = False,
    stage: d.Stage = "checked",
) -> d.VersionRef:
    body = d.Claim(
        digest(name),
        "behavior",
        "gap" if gap else "supported",
        stage,
        ("read",),
        () if gap else (d.Evidence(digest("ev"), "outcome"),),
        parents,
        "open" if gap else "accepted",
        primary.LEAD if gap else None,
    )
    return db.append(primary.event(name, body), expected_revision=0).version


def history_reading(
    db: d.DecisionStore, scope: d.VersionRef, *, failed: bool
) -> d.VersionRef:
    reading = primary.observation(scope, "files_present")
    if failed:
        reading = replace(
            reading,
            outcome=d.ObservationStatus.FAILED,
            coverage=d.Coverage(1, 0),
            gaps=("failed",),
        )
    return db.append(primary.event("reading", reading), expected_revision=0).version


def test_named_gap_cannot_hide_a_failed_sibling(tmp_path: Path) -> None:
    db = primary.store(tmp_path)
    scope = db.append(primary.event("grant"), expected_revision=0).version
    bad = history_reading(db, scope, failed=True)
    gap = history_claim(db, "gap", (scope,), gap=True)
    combined = history_claim(db, "combined", (bad, gap))
    view = db.check_current(combined)
    assert (scope.position, bad.position, gap.position, combined.position) == (
        1,
        2,
        3,
        4,
    )
    assert view.fate and view.fate.interruption == d.PinChange(gap, "failed")
    with pytest.raises(c._Hold) as refusal:  # pyright: ignore[reportPrivateUsage] -- RV-S exercises the history reader directly
        c._history(combined, view, frozenset({gap}))  # pyright: ignore[reportPrivateUsage]
    assert refusal.value.reason == "failed"


@pytest.mark.parametrize(
    "case",
    ["gap", "clean", "failed", "nested", "under-gap", "not-named", "failed-between"],
)
def test_missing_lineage_exempts_only_the_named_gap(tmp_path: Path, case: str) -> None:
    h = primary.history(tmp_path)
    db = h.db
    reading = history_reading(
        db, h.scope, failed=case in ("failed", "nested", "under-gap")
    )
    parent = reading
    if case in ("nested", "under-gap", "failed-between"):
        parent = history_claim(db, "earlier-check", (reading,))
    if case == "not-named":
        parent = history_claim(db, "other-gap", (h.scope,), gap=True)
    gap = history_claim(
        db, "gap", (h.scope, parent) if case == "under-gap" else (h.scope,), gap=True
    )
    # Formal intake names one gap explicitly. The source also depends on
    # a stored result whose own parents are outside the selected pins.
    root = db.check_current(h.claim).record
    assert isinstance(root, d.Claim)
    formal = replace(root, dependencies=(*root.dependencies, gap))
    claim = db.append(primary.event("formal", formal), expected_revision=0).version
    h = replace(h, claim=claim, unresolved=(gap,))
    link = history_claim(
        db, "combined", (gap,) if case in ("gap", "under-gap") else (parent, gap)
    )
    if case == "failed-between":
        body = primary.observation(h.scope, "files_present")
        bad = replace(body, outcome=d.ObservationStatus.FAILED, gaps=("failed",))
        db.append(primary.event("reading", bad, generation=2), expected_revision=1)
        db.append(primary.event("reading", body, generation=3), expected_revision=2)
    step, receiver = checked_handoff(h)
    step["rows"].append(
        {"target": "reports", "stage": "checked", "intent": "gap", "pin": gap}
    )
    with prepared(step, receiver) as call:
        (item,) = call.batch.records
        call.batch = replace(
            call.batch,
            records=(
                replace(
                    item,
                    lineage=replace(item.lineage, complete=False, ancestors=(link,)),
                ),
            ),
        )
        with patch.object(db, "check_many", wraps=db.check_many) as snapshots:
            actual = call.check()
    selection = snapshots.call_args.args[0]
    assert link in selection and gap in selection and reading not in selection
    assert not actual.proof
    result, open_row = actual.decisions
    assert open_row.reason == "held"
    if case in ("gap", "clean"):
        assert (actual.verdict, result.reason) == ("report", "unproven")
        assert actual.statement
    else:
        assert (actual.verdict, actual.status, actual.reason, result.reason) == (
            "hold",
            "invalid",
            "failed",
            "failed",
        )
        assert not actual.statement


def test_a_named_gap_is_not_an_exemption_for_a_changed_predecessor(
    tmp_path: Path,
) -> None:
    db = primary.store(tmp_path)
    scope = db.append(primary.event("grant"), expected_revision=0).version
    original = history_claim(db, "work", (scope,))
    dependent = history_claim(db, "combined", (original,))
    body = db.check_current(original).record
    assert isinstance(body, d.Claim)
    changed = replace(
        body, status="gap", disposition="open", next_owner=primary.LEAD, evidence=()
    )
    gap = db.append(
        primary.event("work", changed, generation=2), expected_revision=1
    ).version
    view = db.check_current(dependent)
    assert view.fate and view.fate.interruption == d.PinChange(gap, "failed")
    with pytest.raises(c._Hold) as refusal:  # pyright: ignore[reportPrivateUsage]
        c._history(dependent, view, frozenset({gap}))  # pyright: ignore[reportPrivateUsage]
    assert refusal.value.reason == "failed"


def test_named_gap_history_walks_each_shared_parent_once(tmp_path: Path) -> None:
    db = primary.store(tmp_path)
    scope = db.append(primary.event("grant"), expected_revision=0).version
    gap = history_claim(db, "gap", (scope,), gap=True)
    held = frozenset({gap})
    branches: list[d.VersionRef] = []

    def measure_graph(
        width: int, unrelated: int, wide: d.VersionRef, diamond: d.VersionRef
    ) -> tuple[int, int, int]:
        checked: dict[d.VersionRef, d.PinChange | None] = {}
        with sql_work() as io:
            one, two = db.check_many((wide, diamond))
            with patch.object(contract, "signal", wraps=contract.signal) as examined:
                c._history(wide, one, held, checked)  # pyright: ignore[reportPrivateUsage]
                assert examined.call_count == width + 3
                c._history(diamond, two, held, checked)  # pyright: ignore[reportPrivateUsage]
                assert examined.call_count == len(checked) == width + 6
        print(
            "Named gap history",
            width,
            "parents",
            unrelated,
            "unrelated",
            len(checked),
            "distinct nodes",
            2 * width + 5,
            "edges",
            dict(io),
        )
        assert not io["sql_writes"] and io["index_reads"] == 1
        return io["index_reads"], io["sql_rows"], len(checked)

    db.append(primary.event("unrelated-0"), expected_revision=0)
    for width in (1, 1000):
        # Restore normal durability before measuring the read.
        with patch.object(storage_files, "_sync", walks.skip_fixture_sync):
            for i in range(len(branches), width):
                branches.append(history_claim(db, f"branch-{i}", (gap,)))
            wide = history_claim(db, f"wide-{width}", tuple(branches))
            left = history_claim(db, f"left-{width}", (wide,))
            right = history_claim(db, f"right-{width}", (wide,))
            diamond = history_claim(db, f"diamond-{width}", (left, right))
        before = measure_graph(width, 1, wide, diamond)
        if width == 1000:
            with patch.object(storage_files, "_sync", walks.skip_fixture_sync):
                for i in range(1, 1000):
                    db.append(primary.event(f"unrelated-{i}"), expected_revision=0)
            assert measure_graph(width, 1000, wide, diamond) == before


@pytest.mark.parametrize("complete", [False, True])
def test_review_handoff_rejects_a_nested_failure_even_when_its_sibling_is_named(
    tmp_path: Path, complete: bool
) -> None:
    h = primary.history(tmp_path, revised=True)
    db = h.db
    failed = history_reading(db, h.scope, failed=True)
    gap = history_claim(db, "named-gap", (h.scope,), gap=True, stage="written")
    body = db.check_current(h.claim).record
    assert isinstance(body, d.Claim)
    formal = replace(body, dependencies=(*body.dependencies, gap))
    claim = db.append(primary.event("formal", formal), expected_revision=0).version
    middle = history_claim(db, "middle", (failed, gap))
    top = history_claim(db, "top", (h.scope, middle, gap), stage="reviewed")
    assert tuple(p.position for p in (failed, gap, middle, top)) == (12, 13, 15, 16)
    for view in db.check_many((middle, top)):
        assert view.fate and view.fate.interruption == d.PinChange(gap, "failed")
    # Reuse the same writer grant and store for the control. Only the
    # formal selection changes, never the top claim or any of its parents.
    context: Trial | None = None
    answers: list[c.ClaimResult] = []
    for named in (True, False) if not complete else (True,):
        form = replace(h, claim=claim, unresolved=(gap,)) if named else h
        step, receiver = checked_handoff(form)
        receiver.context = context
        step["rows"].append(
            {"target": "search", "stage": "reviewed", "pin": top, "source": "review"}
        )
        step["sources"]["review"] = {"target": "search", "stage": "reviewed"}
        if named:
            step["rows"].append(
                {"target": "reports", "stage": "written", "intent": "gap", "pin": gap}
            )
        with prepared(step, receiver) as call:
            context = receiver.context
            suite, review = call.batch.records
            call.batch = replace(
                call.batch,
                records=(
                    suite,
                    replace(review, lineage=replace(review.lineage, complete=complete)),
                ),
            )
            with patch.object(db, "check_many", wraps=db.check_many) as snapshots:
                answer = call.check()
        selection = snapshots.call_args.args[0]
        assert {middle, top, gap} <= set(selection) and failed not in selection
        answers.append(answer)
        print(
            "Nested failure",
            complete,
            named,
            answer.verdict,
            answer.decisions[1].reason,
            answer.statement,
        )
    for answer in answers:
        checked, reviewed = answer.decisions[:2]
        assert checked.proof and reviewed.key.stage == "reviewed"
        assert (answer.verdict, answer.status, answer.reason, reviewed.reason) == (
            "hold",
            "invalid",
            "failed",
            "failed",
        )
        assert not answer.statement and not answer.proof
