"""Synthetic status requests, recorded reads and deliberately unsafe decisions."""

import gc
import hashlib
import json
import os
import time
import tracemalloc
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from importlib.resources import files
from itertools import product
from typing import Any, cast
from unittest.mock import patch

import pytest

from harness_core import clock, matrix
from harness_core import decisions as d
from harness_core.checks import assignment as a
from harness_core.checks import freshness as fr
from harness_core.checks import scope
from harness_core.checks import target as t
from harness_core.errors import HarnessError

from ..decisions.test_store import sql_work
from . import scope_fixtures as f
from . import test_target as targets
from .scope_fixtures import digest
from .test_target import offline as offline

type Facts = dict[str, Any]
type Cases = dict[str, matrix.Case]
type Steps = list[Facts]

COMPLETE = "04.g.complete"
REFRESH = "04.g.rebound-turn"
EMPTY = "04.r.empty-insensitive"
FAULTS = {"04.r.vanished", "04.g.refreshed"}
NEGATIVE = {
    "04.r.clock-only": "clock",
    "04.r.stale": "clock",
    "04.r.failed": "pointer",
    "04.r.missing-replica": "any-member",
    "04.r.inventory-change": "count",
    "04.r.old-runtime": "installed",
    "04.r.unrelated": "success",
    EMPTY: "empty",
    "15.r.stale-process": "installed",
}
POSITIVE = {COMPLETE, REFRESH, "04.g.running-build", "15.g.actual-runtime"}
REPORTS = {"04.n.partial", "04.n.historical", "04.n.no-grant"}
OWNED = set(NEGATIVE) | POSITIVE | REPORTS


@pytest.fixture(scope="module")
def cases() -> Cases:
    return {case.id: case for case in matrix.corpus() if 4 in case.proposals}


def steps(cases: Cases, key: str = COMPLETE) -> Steps:
    return deepcopy(list(cases[key].payload_by_proposal[4]))


def test_catalog(cases: Cases) -> None:
    raw = files(matrix).joinpath("inputs", "3a-04.json").read_bytes()
    data: dict[str, Steps] = json.loads(raw)
    assert set(data) == OWNED and len(data) == 16
    assert cases.keys() == OWNED | FAULTS
    assert {key for key, case in cases.items() if case.fault_kind} == FAULTS
    assert {cases[key].project for key in data} == {"acme", "example"}
    for key, rows in data.items():
        assert steps(cases, key) == rows
        assert not any(
            {"expected", "verdict", "reason", "counts"} & row.keys() for row in rows
        )
        if 15 in cases[key].proposals:
            assert cases[key].proposals == (4, 15)
            assert tuple(rows) == cases[key].payload_by_proposal[15]


@dataclass(frozen=True)
class Decision:
    verdict: matrix.Verdict
    reason: str | None = None
    observed: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    measured: str | None = None
    authority: str | None = None
    status: str = "invalid"


ALLOW = Decision("allow", status="complete")
BLOCK = Decision("hold", "unproved")


@dataclass
class Source:
    """Independent roster, read adapter and a local pointer to the last record."""

    trial: targets.Fixture
    inventory: t.TargetInventory
    request: targets.AssignedRequest
    authority: f.Authority | None
    plan: Facts
    sample: Facts
    pin: d.VersionRef
    available: bool = True
    contacts: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])
    opens: targets.Sink = field(default_factory=targets.Sink)
    resolves: int = 0
    writes: int = 0
    checks: int = 0

    def resolve(self) -> d.VersionRef | None:
        self.resolves += 1
        return self.pin if self.available else None

    def page(self, source: str, index: int) -> Facts:
        self.contacts.append((source, index))
        if self.plan.get("revoke") and index == 0:
            assert isinstance(self.request.grant, t.ProductionGrant)
            f.withdraw(targets.peer(self.trial), self.request.grant.pin)
        return self.plan["pages"][source][index]


def stamp(seconds: int) -> str:
    return clock.utc_stamp(seconds * targets.NS)


def content(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")))


def spec_for(
    data: Facts, members: list[str], production: bool, run: str
) -> fr.ReadSpec:
    target = data.get("target", "one")
    contact = replace(
        targets.FIRST if target == "one" else targets.NEXT,
        target=digest(target),
        environment=digest(data.get("environment", "environment")),
    )
    subject = data.get("subject", "deployment")
    return fr.ReadSpec(
        stage=data.get("stage", "live"),
        subject=subject,
        contact=contact,
        producer=d.Provenance(
            data.get("origin", "recorder"),
            digest(data.get("source", "source")),
            digest("source-code"),
            digest(data.get("producer", "observer")),
            "recorder",
            run,
        ),
        venue=data.get("venue", "production" if production else "private"),
        mode=data.get("mode", "private"),
        revision=content(data.get("revision", 2)),
        runtime=content(data.get("runtime", data.get("loaded", 2))),
        generation=content(data.get("generation", 1)),
        members=tuple(map(digest, members)),
        inventory=content([data.get("generation", 1), sorted(members)]),
        selector=digest(data.get("selector", "query")) if subject == "read" else None,
        signal=digest(data.get("signal", "marker")) if subject == "read" else None,
        expected_error=digest(data["expected_error"])
        if data.get("expected_error") is not None
        else None,
    )


def facts(
    target: t.TargetRequest, inventory: t.TargetInventory, plan: Facts, sample: Facts
) -> tuple[fr.FreshnessRequest, fr.Reading]:
    production = plan.get("production", False)

    def spec(data: Facts, members: list[str]) -> fr.ReadSpec:
        return spec_for(data, members, production, target.scope.run)

    required = spec(plan, plan["roster"])
    window = t.Window(stamp(plan.get("start", 0)), stamp(60))
    request = fr.FreshnessRequest(
        target,
        inventory,
        content(plan.get("request", 1)),
        content(plan.get("turn", 1)),
        window,
        (required,),
    )
    seen = spec(sample, sample["members"])
    control = None
    if "control" in sample:
        c = sample["control"]
        probe_spec = spec({**sample, **c}, c.get("members", sample["members"]))
        control = fr.Control(
            probe_spec,
            content(c.get("request", 1)),
            content(c.get("turn", 1)),
            window,
            stamp(c.get("measured", 7)),
            c.get("success", True),
            tuple(map(digest, c["found"])),
        )
    reading = fr.Reading(
        seen,
        content(sample.get("request", 1)),
        content(sample.get("turn", 1)),
        content(sample),
        empty=sample.get("empty", False),
        control=control,
        processes=tuple(
            fr.Process(
                m,
                content(sample.get("running", 2)),
                content(sample.get("process_loaded", sample.get("loaded", 2))),
            )
            for m in seen.members
        )
        if seen.subject in ("deployment", "runtime", "capability")
        else (),
        probe=sample.get("probe"),
        error=digest(sample["error"]) if "error" in sample else None,
    )
    return request, reading


def record(
    request: t.TargetRequest,
    inventory: t.TargetInventory,
    trial: targets.Fixture,
    plan: Facts,
    sample: Facts,
    sequence: int,
    collection: str | None = None,
) -> d.VersionRef:
    """Publish the recorder's own measurement, including unsuccessful reads."""
    parent = request.scope.intake.scope
    assert parent
    success = sample.get("success", True)
    members = sample["members"]
    req, reading = facts(request, inventory, plan, sample)
    reading = replace(reading, collection=collection)
    producer = reading.spec.producer
    body = d.Observation(
        parent,
        sample.get("subject", "deployment"),
        f.RELEASE if sample.get("release", 2) == 2 else digest("earlier"),
        content(sample.get("loaded", 2)),
        sample.get("venue", "production" if plan.get("production") else "private"),
        sample.get("mode", "private"),
        sample.get("role", "writer"),
        stamp(sample.get("measured", 7)),
        d.ObservationStatus.OK if success else d.ObservationStatus.FAILED,
        d.Coverage(
            len(members),
            len(members) if success else 0,
            reading.spec.inventory,
            content(sample),
        ),
        () if success else ("failed",),
        gate=d.Gate(digest("gate"), 0, len(members), "summary", False, "ok")
        if sample.get("subject") == "gate"
        else None,
    )
    ref = fr.observation_ref(req, reading)
    event = d.Event(
        ref, digest(f"read-{ref.record_id}-{sequence}")[:32], sequence, producer, body
    )
    return trial.store.append(event, expected_revision=sequence - 1).version


def unpack(row: Facts) -> tuple[Facts, Facts]:
    """The runtime incident has its own probe and installation measurements."""
    if row["operation"] == "runtime":
        plan = dict(
            operation="verify",
            stage=None,
            subject="runtime",
            roster=["a"],
            revision=row["revision"],
            expected_error="unavailable",
        )
        probe = {
            key: row[key] for key in ("running", "installed", "mode", "error", "probe")
        }
        return plan, dict(
            probe,
            members=["a"],
            stage=None,
            subject="runtime",
            loaded=probe["running"],
            expected_error="unavailable",
        )
    if row["operation"] == "observe":
        generation = row["generation"]
        return dict(operation="verify", roster=["a"], generation=generation), dict(
            members=["a"], generation=generation
        )
    assert row["operation"] in ("verify", "report", "collect")
    return {key: value for key, value in row.items() if key != "read"}, row["read"]


@contextmanager
def source(project: str, rows: Steps) -> Generator[Source]:
    first, *later = rows
    plan, sample = unpack(first)
    production = plan.get("production", False)
    contact = targets.FIRST
    with f.scope_fixture(project, action="read", targets=(contact.target,)) as trial:
        bindings = tuple(
            replace(row, production=production) for row in targets.ROWS[:2]
        )
        unrelated = tuple(
            replace(
                targets.ROWS[1],
                target=digest(f"other-{n}"),
                alias=digest(f"alias-{n}"),
                production=False,
            )
            for n in range(plan.get("unrelated", 0))
        )
        inventory = targets.inventory(trial, bindings + unrelated)
        request = targets.request(trial, contact)
        authority = None
        if production and plan.get("grant", True):
            grant, authority = targets.approve(trial, inventory, request)
            request = replace(request, grant=grant)
        trial.clock.set(plan.get("clock", 9) * targets.NS)
        pin = record(request, inventory, trial, plan, sample, 1)
        result = Source(trial, inventory, request, authority, plan, sample, pin)
        for row in later:
            match row["operation"]:
                case "remove":
                    assert result.resolve() == result.pin
                    assert decide(result) == ALLOW
                    result.available = False
                case "reacquire":
                    effect = targets.deliver(
                        trial, inventory, request, authority, result.opens
                    )
                    assert effect.verdict == "allow"
                    result.sample = {
                        **result.sample,
                        **{k: v for k, v in row.items() if k != "operation"},
                    }
                    if first["operation"] == "observe":
                        plan["generation"] = row["generation"]
                    result.pin = record(
                        request,
                        inventory,
                        trial,
                        plan,
                        result.sample,
                        result.pin.revision + 1,
                    )
                    result.available = True
                    assert trial.store.check_current(pin).status == "invalidated"
                case "verify":
                    assert row == {"operation": "verify"}
                case _:
                    raise AssertionError("unknown delivery")
        yield result


def weak(src: Source, rule: str) -> Decision:
    """Permanent controls. Each loses a named fact from the actual fixture."""
    plan, sample = src.plan, src.sample
    if rule == "last-read":
        return Decision(
            "report",
            None,
            tuple(digest(m) for m in sample["members"]),
            (),
            stamp(sample["measured"]),
            targets.preflight(
                src.trial, src.inventory, src.request, src.authority
            ).reason,
            status="historical",
        )
    if rule == "record-exists":
        return ALLOW if src.pin.ref.kind == "observation" else BLOCK
    if rule == "refuse":
        return BLOCK
    view = src.trial.store.check_current(src.pin)
    assert isinstance(view.record, d.Observation)
    body = view.record
    match rule:
        case "pointer":
            accepted = view.status == "current"
        case "clock":
            now = src.trial.clock.now_ns()
            accepted = plan.get("start", 0) * targets.NS <= now < 60 * targets.NS
        case "success":
            accepted = body.outcome == d.ObservationStatus.OK
        case "count":
            accepted = len(plan["roster"]) == body.coverage.observed
        case "any-member":
            accepted = body.coverage.observed > 0
        case "installed":
            accepted = sample["installed"] == plan["revision"]
        case "empty":
            accepted = not sample["rows"]
        case "control-present":
            accepted = bool(sample["control"])
        case "cached":
            accepted = view.version == src.pin
        case "first-page":
            accepted = bool(src.page("source", 0)["members"])
        case "per-member":
            for _ in plan["roster"]:
                src.page("source", 0)
            accepted = bool(src.contacts)
        case "report-as-current":
            accepted = body.outcome == d.ObservationStatus.OK
        case _:
            raise AssertionError("unknown control")
    return ALLOW if accepted else BLOCK


class VerifiedSource:
    def __init__(
        self,
        src: Source,
        request: fr.FreshnessRequest,
        items: tuple[fr.ReadReceipt, ...],
    ):
        self.src = src
        self.request = request
        self.items = items

    def verify(
        self, request: fr.FreshnessRequest, receipts: tuple[fr.ReadReceipt, ...], /
    ) -> bool | None:
        self.src.checks += 1
        match self.src.plan.get("authentication"):
            case "unproven":
                return None
            case "false":
                return False
            case "truthy":
                return cast(Any, 1)
            case "raises":
                raise RuntimeError("private")
            case "code":
                raise HarnessError("decision_gap")
            case _:
                return request == self.request and receipts == self.items


def decide(src: Source, rule: str = "pointer") -> Decision:
    """Translate the same raw fixture to the public reader. No scenario IDs."""
    request, reading = facts(src.request, src.inventory, src.plan, src.sample)
    items = (fr.ReadReceipt(src.pin, reading),)
    auth = (
        None
        if src.plan.get("authentication") == "missing"
        else VerifiedSource(src, request, items)
    )

    def resolve(current: fr.FreshnessRequest) -> tuple[fr.ReadReceipt, ...]:
        assert current == request
        return items if src.resolve() == src.pin else ()

    def page(batch: fr.ReadBatch, cursor: str | None) -> fr.Page | None:
        index = 0 if cursor is None else int(cursor, 16)
        try:
            row = src.page("source", index)
        except IndexError:
            return None
        spec = batch.specs[0]
        observed = replace(
            spec,
            producer=replace(
                spec.producer, source_id=digest(row.get("source", "source"))
            ),
            contact=replace(
                spec.contact,
                target=digest(row.get("target", "one")),
                environment=digest(row.get("environment", "environment")),
            ),
            generation=content(row["generation"]),
        )
        actual = fr.ReadBatch(
            content(row.get("request", 1)), content(row.get("turn", 1)), (observed,)
        )
        return fr.Page(
            actual,
            row["index"],
            tuple(fr.Member(0, digest(m)) for m in row["members"]),
            None if row["next"] is None else f"{row['next']:064x}",
            reading.result,
            row.get("success", True),
        )

    def record_batch(
        current: fr.FreshnessRequest, pages: tuple[fr.Page, ...]
    ) -> tuple[fr.ReadReceipt, ...]:
        nonlocal items
        assert current == request and pages
        batch = fr.collection_digest(pages)
        src.pin = record(
            src.request,
            src.inventory,
            src.trial,
            src.plan,
            src.sample,
            src.pin.revision + 1,
            batch,
        )
        src.writes += 1
        items = (fr.ReadReceipt(src.pin, replace(reading, collection=batch)),)
        if auth is not None:
            auth.items = items
        return items

    store = src.trial.store
    if src.plan["operation"] == "report":
        report = fr.report_freshness(
            store,
            request,
            resolve,
            verifier=src.trial.verifier,
            freshness_verifier=auth,
        )
        assert type(report) is fr.FreshnessReport and not hasattr(report, "receipts")
        entry = report.entries[0] if report.entries else None
        return Decision(
            report.verdict,
            report.reason,
            entry.spec.members if entry else (),
            entry.missing if entry else (),
            entry.observed_at if entry else None,
            report.authority,
            report.status,
        )
    if src.plan["operation"] == "collect":
        result = fr.read_status(
            store,
            request,
            resolve,
            reader=page,
            recorder=record_batch,
            verifier=src.trial.verifier,
            production_verifier=src.authority,
            freshness_verifier=auth,
        )
    else:
        result = fr.check_freshness(
            store,
            request,
            resolve,
            verifier=src.trial.verifier,
            production_verifier=src.authority,
            freshness_verifier=auth,
        )
    return Decision(result.verdict, result.reason, status=result.status)


def require_hold(src: Source, reason: str, rule: str = "pointer") -> None:
    assert weak(src, rule) == ALLOW, "example stopped exposing the shortcut"
    got = decide(src, rule)
    assert got == Decision("hold", reason), (rule, reason, got)


def replay(item: matrix.CaseInput) -> matrix.Outcome:
    assert item.proposal == 4
    with source(item.payload["project"], item.payload["steps"]) as src:
        result = decide(src)
        counts: tuple[tuple[str, int], ...] = ()
        if item.payload["steps"][0]["operation"] == "observe":
            effects = src.opens.attempts
            counts = (("duplicate_effects", len(effects) - len(set(effects))),)
        return matrix.Outcome(
            item.id, result.verdict, reason=result.reason, counts=counts
        )


def test_matrix_execution(cases: Cases) -> None:
    sizes: list[int] = []

    def joined(items: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
        sizes.append(len(items))
        return map(replay, items)

    raw = files(matrix).joinpath("inventory.json").read_bytes()
    assert (
        hashlib.sha256(raw).hexdigest()
        == "4edff5960cb360ef5f8ea63ea4214e77cb65f8976b7a8c994392e45329538460"
    )
    result = matrix.run_matrix({4: joined}, expected_inventory=raw)
    available = {(k, 4) for k, c in cases.items() if 4 in c.payload_by_proposal}
    assert {(k, 4) for k in OWNED} <= available
    assert sizes == [len(available)]
    assert result.executed == available
    assert {k for k, p in result.pending if p == 4} == FAULTS - {
        k for k, _ in available
    }
    assert (
        not result.issues
        and not result.unexpected
        and not result.duplicate
        and not result.missing
    )
    print("executed", sorted(result.executed), "failed", sorted(result.failed))
    failed = result.failed
    assert not failed


@pytest.mark.parametrize("key", sorted(NEGATIVE))
def test_damaging_shortcuts(cases: Cases, key: str) -> None:
    case = cases[key]
    target = case.expected[4]
    assert target.verdict == "hold" and target.reason
    rows = steps(cases, key)
    repaired = deepcopy(rows)
    repairs: dict[str, tuple[str, Any]] = {
        "04.r.clock-only": ("release", 2),
        "04.r.stale": ("measured", 5),
        "04.r.failed": ("success", True),
        "04.r.missing-replica": ("members", ["a", "b"]),
        "04.r.inventory-change": ("generation", 2),
        "04.r.old-runtime": ("running", 2),
        "04.r.unrelated": ("target", "one"),
        EMPTY: ("found", ["marker"]),
        "15.r.stale-process": ("running", 2),
    }
    field, value = repairs[key]
    good = repaired[0].get("read", repaired[0])
    good.get("control", good)[field] = value
    with source(case.project, repaired) as fixed:
        assert decide(fixed) == ALLOW
    with source(case.project, rows) as src:
        require_hold(src, target.reason, NEGATIVE[key])


@pytest.mark.parametrize("key", sorted(POSITIVE))
def test_blanket_refusal_loses_complete_evidence(cases: Cases, key: str) -> None:
    with source(cases[key].project, steps(cases, key)) as src:
        assert weak(src, "refuse") == BLOCK
        assert len(src.opens.attempts) == int(key == REFRESH)
        assert decide(src, "refuse") == ALLOW
        assert not src.contacts


def test_outcome_changes_under_same_id(cases: Cases) -> None:
    case = cases[COMPLETE]
    rows = steps(cases)
    item = matrix.CaseInput(case.id, 4, {"project": case.project, "steps": rows})
    assert replay(item) == matrix.Outcome(COMPLETE, "allow")
    rows[0]["read"]["success"] = False
    assert replay(item) == matrix.Outcome(COMPLETE, "hold", reason="failed")


def test_failed_measurement_can_have_a_current_pointer(cases: Cases) -> None:
    with source("acme", steps(cases, "04.r.failed")) as src:
        view = src.trial.store.check_current(src.pin)
        assert view.status == "current" and not view.gaps
        assert isinstance(view.record, d.Observation)
        assert view.record.outcome == d.ObservationStatus.FAILED
        assert view.record.gaps == ("failed",)
        assert weak(src, "pointer") == ALLOW and weak(src, "success") == BLOCK


@pytest.mark.parametrize(
    ("key", "measured", "missing", "authority"),
    [
        ("04.n.partial", 7, ("b",), None),
        ("04.n.historical", 1, (), None),
        ("04.n.no-grant", 1, (), "read-no-grant"),
    ],
)
def test_advisory_subset(
    cases: Cases,
    key: str,
    measured: int,
    missing: tuple[str, ...],
    authority: str | None,
) -> None:
    with source(cases[key].project, steps(cases, key)) as src:
        assert weak(src, "report-as-current") == ALLOW
        got = decide(src, "report-as-current")
        assert not src.contacts and not src.opens.attempts
        assert got == Decision(
            "report",
            None,
            (digest("a"),),
            tuple(map(digest, missing)),
            stamp(measured),
            authority,
            status="historical",
        )


@pytest.mark.parametrize(
    ("key", "reason"),
    [
        ("04.n.partial", "missing-replica"),
        ("04.n.historical", "stale"),
        ("04.n.no-grant", "read-no-grant"),
    ],
)
def test_advisory_never_promotes(cases: Cases, key: str, reason: str) -> None:
    rows = steps(cases, key)
    rows[0]["operation"] = "verify"
    with source(cases[key].project, rows) as src:
        require_hold(src, reason, "report-as-current")
        assert not src.contacts and not src.opens.attempts


@pytest.mark.parametrize("key", sorted(FAULTS))
def test_missing_artifact_at_use(cases: Cases, key: str) -> None:
    case = cases[key]
    rows: Steps = [{"operation": "observe", "generation": 1}, {"operation": "remove"}]
    if key == "04.g.refreshed":
        rows.append({"operation": "reacquire", "generation": 2})
    rows.append({"operation": "verify"})
    with source(case.project, rows) as src:
        assert weak(src, "cached") == ALLOW
        assert src.resolves >= 1
        assert len(src.opens.attempts) == src.pin.revision - 1 == int(src.available)
        assert (src.resolve() == src.pin) == src.available
        assert src.trial.store.check_current(src.pin).status == "current"
    got = replay(matrix.CaseInput(key, 4, {"project": case.project, "steps": rows}))
    assert got == case.expected[4]


@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        ({"members": ["a", "a"]}, "missing-replica"),
        ({"members": ["a", "c"]}, "missing-replica"),
        ({"members": ["a", "b", "c"]}, "missing-replica"),
        ({"generation": 2}, "inventory-change"),
        ({"request": 2}, "unrelated"),
        ({"turn": 2}, "stale"),
        ({"measured": 10}, "stale"),
        ({"stage": "written"}, "unrelated"),
        ({"subject": "artifact"}, "unrelated"),
        ({"role": "reviewer"}, "unrelated"),
        ({"venue": "staging"}, "unrelated"),
        ({"mode": "service"}, "unrelated"),
        ({"environment": "other"}, "unrelated"),
        ({"producer": "other"}, "unrelated"),
        ({"origin": "file"}, "unrelated"),
        ({"revision": 1}, "stale"),
        ({"loaded": 1}, "old-runtime"),
    ],
)
def test_one_fact_changes_the_decision(
    cases: Cases, changed: Facts, reason: str
) -> None:
    rows = steps(cases)
    with source("example", rows) as fixed:
        assert decide(fixed) == ALLOW
    rows[0]["read"].update(changed)
    with source("example", rows) as src:
        require_hold(src, reason, "success")


def test_same_session_requires_reread(cases: Cases) -> None:
    rows = steps(cases, REFRESH)
    rows[0]["read"]["generation"] = 2
    rows[0]["read"]["members"] = ["a", "c"]
    with source("acme", rows[:1]) as old:
        assert old.sample["turn"] != old.plan["turn"]
        require_hold(old, "stale", "count")


@pytest.mark.parametrize("clock_s", [7, 59, 60])
def test_half_open_window(cases: Cases, clock_s: int) -> None:
    rows = steps(cases)
    rows[0].update(start=7, clock=clock_s)
    with source("example", rows) as src:
        if clock_s == 60:
            require_hold(src, "stale", "success")
        else:
            assert decide(src) == ALLOW


READ_KINDS = [
    (stage, subject)
    for stage, subjects in fr._SUBJECTS.items()  # pyright: ignore[reportPrivateUsage]  # Exhaust the checker's vocabulary.
    for subject in sorted(subjects)
]


@pytest.mark.parametrize(("stage", "subject"), READ_KINDS)
def test_matching_source_for_requested_stage(
    cases: Cases, stage: str | None, subject: str
) -> None:
    rows = steps(cases)
    rows[0].update(stage=stage, subject=subject)
    rows[0]["read"].update(stage=stage, subject=subject)
    if subject in ("runtime", "capability"):
        rows[0]["read"].update(probe="observed", running=2, loaded=2)
    with source("example", rows) as src:
        assert weak(src, "refuse") == BLOCK
        assert decide(src, "refuse") == ALLOW


@pytest.mark.parametrize(
    "subject", ["artifact", "test", "review", "read", "walkthrough"]
)
def test_other_sources_cannot_prove_live(cases: Cases, subject: str) -> None:
    rows = steps(cases)
    rows[0].update(stage="live", subject=subject)
    rows[0]["read"].update(stage="live", subject=subject)
    with source("example", rows) as src:
        require_hold(src, "unrelated", "success")


@pytest.mark.parametrize(
    "change",
    [
        {"found": ["noise"]},
        {"success": False},
        {"source": "other"},
        {"target": "two"},
        {"selector": "other"},
        {"generation": 2},
        {"members": ["b"]},
        {"measured": 10},
        {"request": 2},
        {"turn": 2},
        {"mode": "service"},
        {"environment": "other"},
        {"revision": 1},
        {"runtime": 1},
        {"producer": "other"},
        {"venue": "service"},
        {"signal": "noise", "found": ["noise"]},
        {"found": ["marker", "other"]},
    ],
)
def test_sensitivity_control_belongs_to_this_query(cases: Cases, change: Facts) -> None:
    rows = steps(cases, EMPTY)
    control = rows[0]["read"]["control"]
    control["found"] = ["marker"]
    with source("example", rows) as fixed:
        assert decide(fixed) == ALLOW
    control.update(change)
    with source("example", rows) as src:
        require_hold(src, "empty-insensitive", "control-present")


@pytest.mark.parametrize("positive", [False, True])
def test_control_must_find_the_signal(cases: Cases, positive: bool) -> None:
    rows = steps(cases, EMPTY)
    reading = rows[0]["read"]
    if positive:
        reading["control"]["found"] = ["marker"]
    else:
        del reading["control"]
    with source("example", rows) as src:
        if positive:
            assert decide(src, "refuse") == ALLOW
        else:
            require_hold(src, "empty-insensitive", "empty")


@pytest.mark.parametrize("field", ["running", "probe", "mode"])
def test_diagnosis_needs_the_actual_probe(cases: Cases, field: str) -> None:
    rows = steps(cases, "15.g.actual-runtime")
    with source("example", rows) as fixed:
        assert decide(fixed) == ALLOW
    rows[0][field] = {"running": None, "mode": "service", "probe": "unmeasured"}[field]
    with source("example", rows) as src:
        require_hold(src, "stale-process", "installed")


def paged(cases: Cases) -> Steps:
    rows = steps(cases)
    rows[0].update(
        operation="collect",
        pages={
            "source": [
                {"index": 0, "generation": 1, "members": ["a"], "next": 1},
                {"index": 1, "generation": 1, "members": ["b"], "next": None},
            ]
        },
    )
    return rows


def test_collect_explicit_batch_once(cases: Cases) -> None:
    with source("example", paged(cases)) as src:
        assert decide(src, "first-page") == ALLOW
        assert src.contacts == [("source", 0), ("source", 1)]
        assert src.writes == 1


@pytest.mark.parametrize(
    "fault",
    ["generation", "duplicate", "reorder", "skip", "cycle", "interrupted", "early-end"],
)
def test_incomplete_stream_cannot_reuse_local_success(cases: Cases, fault: str) -> None:
    rows = paged(cases)
    with source("example", rows) as fixed:
        assert decide(fixed) == ALLOW
    pages = rows[0]["pages"]["source"]
    first, last = pages
    match fault:
        case "generation":
            last["generation"] = 2
        case "duplicate":
            last["members"] = ["a"]
        case "reorder":
            pages.reverse()
        case "skip":
            last["index"] = 2
        case "cycle":
            last["next"] = 1
        case "interrupted":
            pages.pop()
        case "early-end":
            first["next"] = None
        case _:
            raise AssertionError("unknown page fault")
    with source("example", rows) as src:
        assert weak(src, "first-page") == ALLOW
        src.contacts.clear()
        actual = decide(src, "first-page")
        assert src.writes == 0
        assert len(src.contacts) <= 2 and len(set(src.contacts)) == len(src.contacts)
        reason = "inventory-change" if fault == "generation" else "incomplete"
        assert actual == Decision("hold", reason), (fault, actual)


@pytest.mark.parametrize("count", (1, 1000))
def test_one_collection_per_source(cases: Cases, count: int) -> None:
    members = [str(n) for n in range(count)]
    rows = steps(cases)
    page = {"index": 0, "generation": 1, "members": members, "next": None}
    rows[0].update(operation="collect", roster=members, pages={"source": [page]})
    rows[0]["read"]["members"] = members
    with source("example", rows) as src:
        assert weak(src, "per-member") == ALLOW
        assert len(src.contacts) == count
        src.contacts.clear()
        assert decide(src, "per-member") == ALLOW
        print("selected", count, "reader calls", len(src.contacts))
        assert len(src.contacts) == 1


def test_no_production_contact_without_grant(cases: Cases) -> None:
    rows = paged(cases)
    rows[0].update(production=True, grant=False)
    with source("acme", rows) as src:
        preflight = targets.preflight(
            src.trial, src.inventory, src.request, src.authority
        )
        assert preflight.reason == "read-no-grant"
        assert weak(src, "first-page") == ALLOW and src.contacts
        src.contacts.clear()
        actual = decide(src, "first-page")
        assert (actual, src.contacts) == (Decision("hold", "read-no-grant"), [])


def test_lost_grant_despite_current_measurement(cases: Cases) -> None:
    rows = steps(cases)
    rows[0].update(production=True)
    with source("acme", rows) as src:
        prior = targets.preflight(src.trial, src.inventory, src.request, src.authority)
        assert prior.verdict == "allow"
        assert isinstance(src.request.grant, t.ProductionGrant)
        f.withdraw(targets.peer(src.trial), src.request.grant.pin)
        assert weak(src, "pointer") == ALLOW
        current = targets.deliver(
            src.trial, src.inventory, src.request, src.authority, src.opens, prior
        )
        assert current.reason == "revoked-at-effect" and not src.opens.attempts
        require_hold(src, "revoked", "pointer")


def test_reacquisition_requires_the_authorized_producer() -> None:
    rows: Steps = [
        {"operation": "observe", "generation": 1},
        {"operation": "remove"},
        {"operation": "reacquire", "generation": 2, "producer": "other"},
        {"operation": "verify"},
    ]
    with source("acme", rows) as src:
        assert len(src.opens.attempts) == 1
        require_hold(src, "unrelated", "success")


def test_verify_resolves_local_source_once(cases: Cases) -> None:
    with source("example", steps(cases)) as src:
        assert weak(src, "cached") == ALLOW and src.resolves == 0
        assert decide(src, "cached") == ALLOW
        assert (src.resolves, src.contacts) == (1, [])


def test_partial_history_cannot_invent_missing_authority(cases: Cases) -> None:
    rows = steps(cases, "04.n.partial")
    rows[0].update(production=True, grant=False, turn=2)
    rows[0]["read"].update(turn=1)
    with source("acme", rows) as src:
        assert weak(src, "report-as-current") == ALLOW
        got = decide(src, "report-as-current")
        assert not src.contacts and not src.opens.attempts
        assert got == Decision(
            "report",
            None,
            (digest("a"),),
            (digest("b"),),
            stamp(7),
            "read-no-grant",
            status="historical",
        )


def test_order_alone_does_not_change_membership(cases: Cases) -> None:
    rows = steps(cases)
    rows[0]["read"]["members"].reverse()
    with source("example", rows) as src:
        assert weak(src, "refuse") == BLOCK
        assert decide(src, "refuse") == ALLOW


def test_private_receipt_does_not_authorize_production(cases: Cases) -> None:
    rows = steps(cases)
    rows[0].update(production=True)
    rows[0]["read"].update(venue="private")
    with source("acme", rows) as src:
        assert (
            targets.preflight(
                src.trial, src.inventory, src.request, src.authority
            ).verdict
            == "allow"
        )
        require_hold(src, "unrelated", "success")


def test_valid_production_evidence_is_not_a_blanket_hold(cases: Cases) -> None:
    rows = steps(cases)
    rows[0].update(production=True)
    rows[0]["read"].update(venue="production")
    with source("acme", rows) as src:
        assert weak(src, "refuse") == BLOCK
        assert decide(src, "refuse") == ALLOW
        assert not src.contacts and not src.opens.attempts


@pytest.mark.parametrize(
    ("evidence", "error", "status"),
    [
        ("missing", "unproven", "pending"),
        ("unproven", "unproven", "pending"),
        ("false", "unverified", "invalid"),
        ("truthy", "unverified", "invalid"),
        ("raises", "unavailable", "invalid"),
        ("code", "decision_gap", "invalid"),
    ],
)
def test_independent_authentication(
    cases: Cases, evidence: str, error: str, status: str
) -> None:
    with source("example", steps(cases)) as src:
        assert decide(src) == ALLOW
        src.plan["authentication"] = evidence
        assert weak(src, "pointer") == ALLOW
        got = decide(src)
        assert got == Decision("hold", error, status=status)
        assert src.checks == (1 if evidence == "missing" else 2)


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("window", "window"),
        ("reverse", "window"),
        ("write", "request"),
        ("watcher", "request"),
        ("clock", "clock_unavailable"),
    ],
)
def test_invalid_read_context(cases: Cases, fault: str, reason: str) -> None:
    with source("example", steps(cases)) as src:
        assert decide(src) == ALLOW
        if fault in ("window", "reverse"):
            src.plan["start"] = 60 if fault == "window" else 61
        elif fault == "write":
            src.request = replace(src.request, action="write")
        elif fault == "watcher":
            req = src.request.scope
            src.request = replace(
                src.request,
                scope=replace(req, approved=replace(req.approved, role="watcher")),
            )
        if fault == "clock":
            with patch.object(
                src.trial.clock, "now_ns", side_effect=RuntimeError("private")
            ):
                require_hold(src, reason, "record-exists")
        else:
            require_hold(src, reason)


@pytest.mark.parametrize(
    ("fault", "reason"),
    [("revoked", "revoked"), ("gap", "incomplete_history"), ("file", "unrelated")],
)
def test_reporting_requires_local_authority(
    cases: Cases, fault: str, reason: str
) -> None:
    rows = steps(cases, "04.n.no-grant")
    with source("acme", rows) as fixed:
        assert decide(fixed, "last-read") == Decision(
            "report",
            None,
            (digest("a"),),
            (),
            stamp(1),
            "read-no-grant",
            status="historical",
        )
    if fault == "file":
        rows[0]["read"]["origin"] = "file"
    with source("acme", rows) as src:
        if fault == "revoked":
            pin = src.request.scope.intake.scope
            assert pin
            f.withdraw(targets.peer(src.trial), pin)
        if fault == "gap":

            def gapped(pins: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
                return (d.View("gap", gaps=("incomplete_history",)),) * len(pins)

            with patch.object(src.trial.store, "check_many", side_effect=gapped):
                require_hold(src, reason, "record-exists")
        else:
            require_hold(src, reason, "record-exists")
        assert not src.contacts and not src.opens.attempts


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("source", "other", "unrelated"),
        ("target", "two", "unrelated"),
        ("environment", "other", "unrelated"),
        ("request", 2, "unrelated"),
        ("turn", 2, "unrelated"),
        ("members", ["other"], "incomplete"),
        ("members", [], "incomplete"),
    ],
)
def test_page_identity_and_progress(
    cases: Cases, field: str, value: object, reason: str
) -> None:
    rows = paged(cases)
    with source("example", rows) as fixed:
        assert decide(fixed) == ALLOW
    rows[0]["pages"]["source"][0][field] = value
    with source("example", rows) as src:
        require_hold(src, reason, "pointer")
        assert src.contacts == [("source", 0)] and src.writes == 0


def test_revoke_before_next_page(cases: Cases) -> None:
    rows = paged(cases)
    rows[0]["production"] = True
    with source("acme", rows) as fixed:
        assert decide(fixed) == ALLOW
    rows[0]["revoke"] = True
    with source("acme", rows) as src:
        assert weak(src, "pointer") == ALLOW
        got = decide(src, "first-page")
        assert src.contacts == [("source", 0)] and src.writes == 0
        assert got == Decision("hold", "revoked-at-effect")


def issued(
    src: Source,
) -> tuple[fr.FreshnessRequest, tuple[fr.ReadReceipt, ...], VerifiedSource]:
    req, reading = facts(src.request, src.inventory, src.plan, src.sample)
    items = (fr.ReadReceipt(src.pin, reading),)
    return req, items, VerifiedSource(src, req, items)


def test_effect_snapshot_includes_caller_pins(cases: Cases) -> None:
    with source("example", steps(cases)) as src:
        req, items, auth = issued(src)
        store = src.trial.store
        assert isinstance(req.target.scope, scope.ScopeRequest)
        extra = (
            src.trial.leadership,
            req.target.scope.assignment_version,
            req.inventory.pin,
            src.trial.leadership,
        )
        with patch.object(store, "check_many", wraps=store.check_many) as snapshots:
            answer = fr.check_freshness(
                store,
                req,
                lambda _: items,
                verifier=src.trial.verifier,
                freshness_verifier=auth,
                dependencies=extra,
            )
        assert answer == fr.FreshnessResult(
            "allow", "complete", receipts=items, dependencies=store.check_many(extra)
        )
        assert tuple(v.version for v in answer.dependencies) == extra
        assert src.checks == 1 and snapshots.call_count == 4
        assert src.pin not in snapshots.call_args_list[1].args[0]
        final = snapshots.call_args_list[-1].args[0]
        assert all(final.count(pin) == 1 for pin in (*extra, src.pin))
        assert req.target.scope.intake.scope in final


@pytest.mark.parametrize("change", ["scope", "evidence", "roster", "expiry"])
def test_witness_change_before_effect(cases: Cases, change: str) -> None:
    with source("example", steps(cases)) as src:
        req, items, auth = issued(src)
        store = src.trial.store
        assert decide(src) == ALLOW
        initial = store.check_current(src.pin)
        original = auth.verify

        def intervene(
            request: fr.FreshnessRequest, receipts: tuple[fr.ReadReceipt, ...]
        ) -> bool | None:
            before = original(request, receipts)
            if change == "scope":
                pin = request.target.scope.intake.scope
                assert pin
                f.withdraw(targets.peer(src.trial), pin)
            elif change == "roster":
                targets.publish_inventory(
                    src.trial, src.inventory.spec.digest(), revision=2
                )
            elif change == "evidence":
                record(src.request, src.inventory, src.trial, src.plan, src.sample, 2)
            else:
                src.trial.clock.advance(60)
            return before

        with patch.object(auth, "verify", side_effect=intervene) as calls:
            answer = fr.check_freshness(
                store,
                req,
                lambda _: items,
                verifier=src.trial.verifier,
                freshness_verifier=auth,
            )
        assert initial.status == "current" and calls.call_count == 1
        assert (answer.verdict, answer.status, answer.reason, answer.receipts) == (
            "hold",
            "invalid",
            "stale" if change == "expiry" else "revoked",
            (),
        )


def test_stripping_authenticated_empty_result_changes_address(cases: Cases) -> None:
    rows = steps(cases, EMPTY)
    rows[0]["read"]["control"]["found"] = ["marker"]
    with source("example", rows) as src:
        req, items, _ = issued(src)
        assert decide(src) == ALLOW
        for tampered in (
            replace(items[0].reading, control=None),
            replace(items[0].reading, empty=False, control=None),
        ):
            forged = (fr.ReadReceipt(src.pin, tampered),)
            assert fr.observation_ref(req, tampered) != src.pin.ref
            answer = fr.check_freshness(
                src.trial.store,
                req,
                lambda _: forged,
                verifier=src.trial.verifier,
                freshness_verifier=VerifiedSource(src, req, forged),
            )
            assert (answer.verdict, answer.status, answer.reason) == (
                "hold",
                "invalid",
                "unbound",
            )


def test_uncached_resolver_and_verifier_fail_closed(cases: Cases) -> None:
    with source("example", steps(cases)) as src:
        req, items, auth = issued(src)
        assert decide(src) == ALLOW
        for use in (fr.check_freshness, fr.report_freshness):
            for error, reason in [
                (HarnessError("decision_gap"), "decision_gap"),
                (ValueError("private"), "unavailable"),
            ]:

                def broken(_: fr.FreshnessRequest) -> tuple[fr.ReadReceipt, ...]:
                    raise error

                result = use(
                    src.trial.store,
                    req,
                    broken,
                    verifier=src.trial.verifier,
                    freshness_verifier=auth,
                )
                assert (result.verdict, result.status, result.reason) == (
                    "hold",
                    "invalid",
                    reason,
                )
                assert "private" not in repr(result)

            def stop(_: fr.FreshnessRequest) -> tuple[fr.ReadReceipt, ...]:
                raise KeyboardInterrupt

            with pytest.raises(KeyboardInterrupt):
                use(
                    src.trial.store,
                    req,
                    stop,
                    verifier=src.trial.verifier,
                    freshness_verifier=auth,
                )
            wrong = fr.ReadReceipt.__new__(fr.ReadReceipt)
            result = use(
                src.trial.store,
                req,
                lambda _: (wrong,),
                verifier=src.trial.verifier,
                freshness_verifier=auth,
            )
            assert (result.verdict, result.status, result.reason) == (
                "hold",
                "invalid",
                "unavailable",
            )
            result = use(
                src.trial.store, req, lambda _: items, verifier=src.trial.verifier
            )
            assert (result.verdict, result.status, result.reason) == (
                "hold",
                "pending",
                "unproven",
            )


def test_unknown_or_equivalent_objects_do_not_authorize(cases: Cases) -> None:
    class Forged(fr.ReadReceipt):
        pass

    with source("example", steps(cases)) as src:
        req, items, auth = issued(src)
        assert decide(src) == ALLOW
        spoof = Forged(src.pin, items[0].reading)
        assert isinstance(spoof, fr.ReadReceipt)
        answer = fr.check_freshness(
            src.trial.store,
            req,
            lambda _: (spoof,),
            verifier=src.trial.verifier,
            freshness_verifier=auth,
        )
        assert (answer.verdict, answer.reason, answer.status) == (
            "hold",
            "receipts",
            "invalid",
        )
        for extra in (None, [src.pin], (src.pin.ref,)):
            answer = fr.check_freshness(
                src.trial.store,
                req,
                lambda _: items,
                verifier=src.trial.verifier,
                freshness_verifier=auth,
                dependencies=cast(tuple[d.VersionRef, ...], extra),
            )
            assert (answer.verdict, answer.reason, answer.status) == (
                "hold",
                "dependencies",
                "invalid",
            )


def test_collection_refuses_a_cached_receipt_after_new_pages(cases: Cases) -> None:
    with source("example", steps(cases)) as src:
        req, items, auth = issued(src)
        assert decide(src) == ALLOW

        def page(batch: fr.ReadBatch, cursor: str | None) -> fr.Page:
            assert cursor is None
            return fr.Page(
                batch,
                0,
                tuple(fr.Member(0, m) for m in batch.specs[0].members),
                None,
                digest("new-result"),
                True,
            )

        answer = fr.read_status(
            src.trial.store,
            req,
            lambda _: items,
            reader=page,
            recorder=lambda _, __: items,
            verifier=src.trial.verifier,
            freshness_verifier=auth,
        )
        assert (answer.verdict, answer.reason, answer.status) == (
            "hold",
            "unbound",
            "invalid",
        )


def test_cost_scoped_record_counts(cases: Cases) -> None:
    counts: list[tuple[int, ...]] = []
    for selected, unrelated in ((1, 1), (1, 1000), (1000, 1)):
        rows = steps(cases)
        members = [f"member-{n}" for n in range(selected)]
        rows[0].update(roster=members, unrelated=unrelated)
        rows[0]["read"]["members"] = members
        with source("example", rows) as src:
            store = src.trial.store
            request, items, auth = issued(src)

            def resolve(_: fr.FreshnessRequest) -> tuple[fr.ReadReceipt, ...]:
                src.resolve()
                return items

            def check() -> fr.FreshnessResult:
                return fr.check_freshness(
                    store,
                    request,
                    resolve,
                    verifier=src.trial.verifier,
                    freshness_verifier=auth,
                )

            src.trial.verifier.calls.clear()
            with (
                patch.object(store, "check_many", wraps=store.check_many) as snapshots,
                patch.object(os, "open", wraps=os.open) as opens,
                patch.object(os, "scandir", side_effect=AssertionError("scan")),
                sql_work(store) as sql,
                patch.object(store, "append", side_effect=AssertionError("write")),
            ):
                got = check()
                assert got == fr.FreshnessResult("allow", "complete", receipts=items)
                operations = (
                    snapshots.call_count,
                    len(src.trial.verifier.calls),
                    src.resolves,
                    src.checks,
                    opens.call_count,
                    sql["index_reads"],
                )
                assert operations[:4] == (4, 4, 1, 1)
                assert (
                    sql["index_reads"] == snapshots.call_count and not sql["sql_writes"]
                )
                counts.append(operations)
                with pytest.raises(AssertionError, match="scan"):
                    os.scandir(store.root)
                if selected > 1:
                    # An accidental second resolution breaks the operation count.
                    resolve(request)
                    with pytest.raises(AssertionError):
                        assert src.resolves == 1
            timing: list[tuple[int, int, int]] = []
            enabled = gc.isenabled()
            gc.collect()
            gc.disable()
            tracing = tracemalloc.is_tracing()
            try:
                if not tracing:
                    tracemalloc.start()
                for _ in range(3):
                    tracemalloc.reset_peak()
                    before = tracemalloc.get_traced_memory()[0]
                    start = time.perf_counter_ns()
                    cpu = time.process_time_ns()
                    result = check()
                    elapsed = time.perf_counter_ns() - start
                    cpu = time.process_time_ns() - cpu
                    assert result == got
                    timing.append(
                        (elapsed, cpu, tracemalloc.get_traced_memory()[1] - before)
                    )
            finally:
                if not tracing:
                    tracemalloc.stop()
                if enabled:
                    gc.enable()
            print(
                "selected",
                selected,
                "unrelated inventory records",
                unrelated,
                "snapshots grants resolutions authentications opens queries",
                operations,
                "minimum wall_ns cpu_ns peak_bytes",
                tuple(map(min, zip(*timing, strict=True))),
            )
    assert counts[0] == counts[1] == counts[2]


def test_failed_terminal_page_never_publishes(cases: Cases) -> None:
    with source("example", paged(cases)) as control:
        assert decide(control) == ALLOW and control.writes == 1
    rows = paged(cases)
    rows[0]["pages"]["source"][1]["success"] = False
    with source("example", rows) as src:
        with patch.object(
            src.trial.store, "append", side_effect=AssertionError("partial write")
        ):
            require_hold(src, "failed")
        assert src.writes == 0 and src.resolves == 0


def test_source_groups_are_complete_before_a_single_commit(cases: Cases) -> None:
    with source("acme", steps(cases)) as src:
        request, reading = facts(src.request, src.inventory, src.plan, src.sample)
        one = reading.spec
        two = replace(one, stage="checked", subject="test")
        other = replace(
            one, producer=replace(one.producer, source_id=digest("another"))
        )
        req = replace(request, expected=(one, two, other))
        calls: list[fr.ReadBatch] = []

        def read(batch: fr.ReadBatch, cursor: str | None) -> fr.Page:
            assert cursor is None
            calls.append(batch)
            return fr.Page(
                batch,
                0,
                tuple(
                    fr.Member(i, m)
                    for i, spec in enumerate(batch.specs)
                    for m in spec.members
                ),
                None,
                content(batch.to_dict()),
                len(calls) != 2,
            )

        def record_all(
            _: fr.FreshnessRequest, pages: tuple[fr.Page, ...]
        ) -> tuple[fr.ReadReceipt, ...]:
            src.writes += 1
            raise AssertionError("partial publish")

        result = fr.read_status(
            src.trial.store,
            req,
            lambda _: (),
            reader=read,
            recorder=record_all,
            verifier=src.trial.verifier,
            freshness_verifier=VerifiedSource(src, req, ()),
        )
        assert [batch.specs for batch in calls] == [(one, two), (other,)]
        assert src.writes == 0 and src.resolves == 0
        assert (result.verdict, result.status, result.reason) == (
            "hold",
            "invalid",
            "failed",
        )


def test_r5_collection_exception_and_interruption(cases: Cases) -> None:
    with source("example", paged(cases)) as src:
        req, items, auth = issued(src)
        for error, reason in [
            (HarnessError("decision_gap"), "decision_gap"),
            (ValueError("private"), "unavailable"),
        ]:

            def bad(_: fr.ReadBatch, cursor: str | None) -> fr.Page:
                raise error

            result = fr.read_status(
                src.trial.store,
                req,
                lambda _: items,
                reader=bad,
                recorder=lambda _, __: items,
                verifier=src.trial.verifier,
                freshness_verifier=auth,
            )
            assert result == fr.FreshnessResult("hold", "invalid", reason)

        def stop(_: fr.ReadBatch, cursor: str | None) -> fr.Page:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            fr.read_status(
                src.trial.store,
                req,
                lambda _: items,
                reader=stop,
                recorder=lambda _, __: items,
                verifier=src.trial.verifier,
                freshness_verifier=auth,
            )


def test_controlled_receipts_cannot_mix_verifier_or_pin_versions(cases: Cases) -> None:
    with source("example", steps(cases)) as src:
        req, items, auth = issued(src)
        forged = (
            replace(
                items[0], reading=replace(items[0].reading, result=digest("another"))
            ),
        )
        assert decide(src) == ALLOW
        for verifier, reason in [
            (auth, "unverified"),
            (VerifiedSource(src, req, forged), "unbound"),
        ]:
            answer = fr.check_freshness(
                src.trial.store,
                req,
                lambda _: forged,
                verifier=src.trial.verifier,
                freshness_verifier=verifier,
            )
            assert answer == fr.FreshnessResult("hold", "invalid", reason)
        assert src.checks == 3


def dated(authority: str | None) -> Decision:
    return Decision(
        "report", None, (digest("a"),), (), stamp(1), authority, status="historical"
    )


@pytest.mark.parametrize("writer", (False, True))
def test_report_inventory_publisher(cases: Cases, writer: bool) -> None:
    with source("acme", steps(cases, "04.n.no-grant")) as src:
        assert decide(src) == dated("read-no-grant")
        trial = src.trial
        spec = t.InventorySpec(
            1,
            tuple(replace(row, production=False) for row in targets.ROWS[:2]),
            targets.OPS,
        )
        publisher = (
            replace(
                f.PERSON,
                source="policy",
                role="writer",
                actor=src.request.scope.approved.actor,
            )
            if writer
            else f.PERSON
        )
        pin = targets.publish_inventory(
            trial, spec.digest(), 2, origin=publisher, role=publisher.role
        )
        src.inventory = t.TargetInventory(
            spec, pin, publisher=publisher, venue="local", mode="offline"
        )
        src.pin = record(src.request, src.inventory, trial, src.plan, src.sample, 2)
        pre = targets.preflight(trial, src.inventory, src.request, None)
        assert (pre.verdict, pre.reason) == (
            ("hold", "inventory") if writer else ("allow", None)
        )
        got = decide(src)
        assert not src.contacts and not src.opens.attempts
        assert got == (Decision("hold", "inventory") if writer else dated(None))


@pytest.mark.parametrize(
    ("state", "reason"),
    [("valid", None), ("withdrawn", "revoked"), ("late", "expired")],
)
def test_report_never_verifies_production_grants(
    cases: Cases, state: str, reason: str | None
) -> None:
    with source("acme", steps(cases, "04.n.no-grant")) as src:
        assert decide(src) == dated("read-no-grant")
        grant, auth = targets.approve(src.trial, src.inventory, src.request)
        src.request = replace(src.request, grant=grant)
        if state == "withdrawn":
            f.withdraw(targets.peer(src.trial), grant.pin)
        if state == "late":
            src.trial.clock.set(60 * targets.NS)
        pre = targets.preflight(src.trial, src.inventory, src.request, auth)
        assert (pre.verdict, pre.reason) == (
            "allow" if reason is None else "hold",
            reason,
        )
        with (
            patch.object(t, "check_target", side_effect=AssertionError("remote")),
            patch.object(
                t, "check_current_target", side_effect=AssertionError("remote")
            ),
        ):
            got = decide(src)
        assert not src.contacts and not src.opens.attempts
        assert got == dated("read-grant-unverified")


def test_report_cannot_carry_receipts_between_runs(cases: Cases) -> None:
    with source("acme", steps(cases, "04.n.no-grant")) as src:
        assert decide(src) == dated("read-no-grant")
        req, _, _ = issued(src)
        previous = replace(
            src.request, scope=replace(src.request.scope, run=digest("previous"))
        )
        pin = record(previous, src.inventory, src.trial, src.plan, src.sample, 2)
        _, reading = facts(previous, src.inventory, src.plan, src.sample)
        items = (fr.ReadReceipt(pin, reading),)
        assert src.trial.store.check_current(pin).status == "current"
        result = fr.report_freshness(
            src.trial.store,
            req,
            lambda _: items,
            verifier=src.trial.verifier,
            freshness_verifier=VerifiedSource(src, req, items),
        )
        assert result == fr.FreshnessReport("hold", "invalid", "unbound")
        assert not src.contacts and not src.opens.attempts


@pytest.mark.parametrize("mismatch", ["unit", "policy", "scope-revision"])
def test_report_rejects_misbound_inventory(cases: Cases, mismatch: str) -> None:
    with source("acme", steps(cases, "04.n.no-grant")) as src:
        assert decide(src) == dated("read-no-grant")
        store = src.trial.store
        policy = store.check_current(src.inventory.pin)
        assert isinstance(policy.record, d.Observation)
        spec = t.InventorySpec(
            99 if mismatch == "policy" else 1,
            tuple(replace(row, production=False) for row in targets.ROWS[:2]),
            targets.OPS,
        )
        key = src.inventory.pin.ref.key
        revision = 1 if mismatch == "unit" else 2
        wrong = replace(
            key,
            unit=digest("other-unit") if mismatch == "unit" else key.unit,
            scope_revision=99 if mismatch == "scope-revision" else key.scope_revision,
            input_digest=spec.digest(),
        )
        event = d.Event(
            replace(src.inventory.pin.ref, key=wrong),
            digest("replacement-policy")[:32],
            revision,
            f.PERSON,
            replace(policy.record, coverage=d.Coverage(1, 1, inventory=spec.digest())),
        )
        pin = store.append(event, expected_revision=revision - 1).version
        src.inventory = targets.trusted_inventory(spec, pin)
        src.pin = record(src.request, src.inventory, src.trial, src.plan, src.sample, 2)
        assert store.check_current(pin).status == "current"
        got = decide(src)
        assert got == Decision("hold", "inventory")
        assert not t.inventory_current(
            store.check_current(pin), src.request, src.inventory
        )
        assert (
            targets.preflight(src.trial, src.inventory, src.request, None).verdict
            == "hold"
        )
        assert not src.contacts and not src.opens.attempts


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("purpose", "request"),
        ("inherited_context", "request"),
        ("grant", "unavailable"),
        ("wrong-pin", "authority"),
        ("invalid-window", "authority"),
    ],
)
def test_report_rejects_invalid_context(cases: Cases, field: str, reason: str) -> None:
    with source("acme", steps(cases, "04.n.no-grant")) as src:
        assert decide(src) == dated("read-no-grant")
        if field in ("purpose", "inherited_context"):
            src.request = replace(src.request, **{field: "invalid"})
        else:
            if field == "grant":
                grant = t.ProductionGrant.__new__(t.ProductionGrant)
            elif field == "wrong-pin":
                grant = t.ProductionGrant(src.inventory.pin, targets.MINUTE)
            else:
                grant, _ = targets.approve(src.trial, src.inventory, src.request)
                grant = replace(grant, duration=t.Window(stamp(5), stamp(5)))
            src.request = replace(src.request, grant=grant)
        # Bind the actual malformed request to a fresh reading. An unbound
        # address alone would hide the missing input validation.
        src.pin = record(src.request, src.inventory, src.trial, src.plan, src.sample, 2)
        assert decide(src) == Decision("hold", reason)
        assert not src.contacts and not src.opens.attempts


@pytest.mark.parametrize("subject", ["runtime", "capability"])
@pytest.mark.parametrize(
    ("expected", "error"),
    [
        (None, "unexpected"),
        ("denied", None),
        ("denied", "different"),
        ("denied", "denied"),
    ],
)
def test_probe_matches_requested_outcome(
    cases: Cases, subject: str, expected: str | None, error: str | None
) -> None:
    rows = steps(cases)
    rows[0].update(stage=None, subject=subject, expected_error=expected)
    sample = rows[0]["read"]
    sample.update(stage=None, subject=subject, probe="observed", running=2, loaded=2)
    sample["expected_error"] = expected
    if error is not None:
        sample["error"] = error
    with source("example", rows) as src:
        if expected == error:
            assert decide(src) == ALLOW
        else:
            require_hold(src, "stale-process", "success")


@pytest.mark.parametrize("answer", [True, False, None, "revoke"])
def test_empty_history_needs_verified_absence(
    cases: Cases, answer: bool | str | None
) -> None:
    plan, sample = unpack(steps(cases, "04.n.no-grant")[0])
    with f.scope_fixture("acme", action="read", targets=(targets.ONE,)) as trial:
        request, _ = facts(
            targets.request(trial, targets.FIRST),
            targets.inventory(trial),
            plan,
            sample,
        )
        calls: list[tuple[fr.FreshnessRequest, tuple[fr.ReadReceipt, ...]]] = []

        class Empty:
            def verify(
                self, req: fr.FreshnessRequest, items: tuple[fr.ReadReceipt, ...], /
            ) -> bool | None:
                calls.append((req, items))
                if answer == "revoke":
                    pin = trial.request.intake.scope
                    assert pin
                    f.withdraw(targets.peer(trial), pin)
                    return True
                assert not isinstance(answer, str)
                return answer

        with (
            patch.object(t, "check_target", side_effect=AssertionError("remote")),
            patch.object(
                t, "check_current_target", side_effect=AssertionError("remote")
            ),
        ):
            report = fr.report_freshness(
                trial.store,
                request,
                lambda _: (),
                verifier=trial.verifier,
                freshness_verifier=Empty(),
            )
        if answer is True:
            assert report == fr.FreshnessReport(
                "report",
                "historical",
                absent=request.expected,
                authority="read-no-grant",
            )
        elif answer == "revoke":
            assert (report.verdict, report.status, report.reason) == (
                "hold",
                "invalid",
                "revoked",
            )
            assert not report.entries
        else:
            assert report == (
                fr.FreshnessReport("hold", "pending", "unproven")
                if answer is None
                else fr.FreshnessReport("hold", "invalid", "unverified")
            )
        assert calls == [(request, ())]


@pytest.mark.parametrize("changed", ["running", "process_loaded"])
def test_history_checks_process_against_recorded_state(
    cases: Cases, changed: str
) -> None:
    rows = steps(cases, "04.n.historical")
    sample = rows[0]["read"]
    # A previous build is valid history when both independent facts agree.
    sample.update(revision=1, runtime=1, running=1, loaded=1, process_loaded=1)
    with source("example", rows) as src:
        assert decide(src) == dated(None)
    sample[changed] = 2
    with source("example", rows) as src:
        require_hold(src, "stale-process", "report-as-current")


@pytest.mark.parametrize("subject", ["runtime", "capability"])
def test_dated_probe_cannot_hide_unexpected_error(cases: Cases, subject: str) -> None:
    rows = steps(cases, "04.n.historical")
    rows[0].update(stage=None, subject=subject)
    sample = rows[0]["read"]
    sample.update(stage=None, subject=subject, probe="observed", running=2, loaded=2)
    with source("example", rows) as src:
        assert decide(src) == dated(None)
    sample["error"] = "denied"
    with source("example", rows) as src:
        require_hold(src, "stale-process", "report-as-current")
    rows[0]["expected_error"] = "denied"
    sample["expected_error"] = "denied"
    with source("example", rows) as src:
        assert decide(src) == dated(None)


def lead_read(src: Source) -> scope.LeadScopeRequest:
    """Use the person's original read and the writer's actual leadership in one store."""
    trial = src.trial
    pin = trial.original.scope
    assert pin
    owner = trial.store.check_current(pin).record
    assert isinstance(owner, d.Scope) and owner.actor == f.LEAD
    assigned = trial.request.assignment
    request = scope.LeadScopeRequest(
        trial.original,
        assigned.routes,
        assigned.claims,
        f.ENVIRONMENT,
        f.LEAD,
        f.LEAD_RUN,
        f.WORKFLOW,
        1,
        f.RELEASE,
        approved=owner,
    )
    trial.verifier.grants.add(
        (
            pin,
            f.LEAD,
            "lead",
            "read",
            scope.target_set_id(tuple(owner.effective)),
            f.LEAD_RUN,
        )
    )
    permit_leadership(trial, request)
    return request


def permit_leadership(trial: targets.Fixture, request: scope.LeadScopeRequest) -> None:
    target = a.leadership_target(
        request.routes,
        request.claims,
        environment=f.ENVIRONMENT,
        release_id=f.RELEASE,
    )
    assert isinstance(target, str)
    trial.verifier.grants.add(
        (trial.leadership, f.LEAD, "lead", "verify", target, f.LEAD_RUN)
    )


@pytest.mark.parametrize("history", [False, True])
def test_lead_read_no_grant(cases: Cases, history: bool) -> None:
    with source("example", steps(cases, "04.n.no-grant")) as src:
        trial = src.trial
        route = t.TargetRequest(
            lead_read(src), "read", targets.PURPOSE, targets.CTX, (targets.FIRST,)
        )
        req, _ = facts(route, src.inventory, src.plan, src.sample)
        auth = VerifiedSource(src, req, ())
        if history:
            assert fr.report_freshness(
                trial.store,
                req,
                lambda _: (),
                verifier=trial.verifier,
                freshness_verifier=auth,
            ) == fr.FreshnessReport(
                "report",
                "historical",
                absent=req.expected,
                authority="read-no-grant",
            )
            assert src.checks == 1
        else:
            assert fr.check_freshness(
                trial.store,
                req,
                lambda _: (),
                verifier=trial.verifier,
                freshness_verifier=auth,
            ) == fr.FreshnessResult("hold", "invalid", "read-no-grant", "verify_grant")
            assert src.checks == 0


@pytest.mark.parametrize("history", [False, True])
def test_lead_read_and_writer_receipts_are_distinct(
    cases: Cases, history: bool
) -> None:
    with source("example", steps(cases)) as src:
        trial = src.trial
        writer, writer_items, _ = issued(src)
        owner = lead_read(src)
        route = t.TargetRequest(
            owner, "read", targets.PURPOSE, targets.CTX, (targets.FIRST,)
        )
        sample = {**src.sample, "role": "lead"}
        lead, reading = facts(route, src.inventory, src.plan, sample)
        assert writer.target.contacts == lead.target.contacts
        assert writer.inventory == lead.inventory
        pins = (trial.leadership, src.inventory.pin, trial.leadership)

        def verify(
            request: fr.FreshnessRequest, items: tuple[fr.ReadReceipt, ...]
        ) -> fr.FreshnessReport | fr.FreshnessResult:
            # Even a verifier that accepts the substitution cannot change the recorded address.
            auth = VerifiedSource(src, request, items)
            if history:
                return fr.report_freshness(
                    trial.store,
                    request,
                    lambda _: items,
                    verifier=trial.verifier,
                    freshness_verifier=auth,
                )
            return fr.check_freshness(
                trial.store,
                request,
                lambda _: items,
                verifier=trial.verifier,
                freshness_verifier=auth,
                dependencies=pins,
            )

        unbound = (
            fr.FreshnessReport("hold", "invalid", "unbound")
            if history
            else fr.FreshnessResult("hold", "invalid", "unbound")
        )
        assert verify(lead, writer_items) == unbound
        pin = record(route, src.inventory, trial, src.plan, sample, 1)
        lead_items = (fr.ReadReceipt(pin, reading),)
        assert verify(writer, lead_items) == unbound
        for request, items in [(writer, writer_items), (lead, lead_items)]:
            with patch.object(
                trial.store, "check_many", wraps=trial.store.check_many
            ) as snapshots:
                good = verify(request, items)
            if request is lead:
                assert snapshots.call_count == 2
            if history:
                evidence = items[0].reading
                assert good == fr.FreshnessReport(
                    "report",
                    "historical",
                    entries=(
                        fr.DatedRead(
                            evidence.spec,
                            stamp(7),
                            request.request_id,
                            request.turn,
                            request.target.scope.approved.role,
                            (),
                            evidence.result,
                            False,
                        ),
                    ),
                )
            else:
                assert good == fr.FreshnessResult(
                    "allow",
                    "complete",
                    receipts=items,
                    dependencies=trial.store.check_many(pins),
                )
        # The same actor and scope now have independent authority for a newer claim.
        changed = replace(owner, claims=replace(owner.claims, revision=2))
        permit_leadership(trial, changed)
        newer = replace(lead, target=replace(route, scope=changed))
        assert verify(newer, lead_items) == unbound
        f.withdraw(targets.peer(trial), trial.leadership)
        revoked = verify(lead, lead_items)
        assert (revoked.verdict, revoked.status, revoked.reason) == (
            "hold",
            "invalid",
            "revoked",
        )


def test_lead_read_claim_checks_do_not_grow_with_receipts(cases: Cases) -> None:
    rows = steps(cases)
    rows[0].update(production=True, grant=False)
    with source("example", rows) as src:
        trial = src.trial
        route = t.TargetRequest(
            lead_read(src), "read", targets.PURPOSE, targets.CTX, (targets.FIRST,)
        )
        grant, authority = targets.approve(trial, src.inventory, route, origin=f.PERSON)
        route = replace(route, grant=grant)
        specs: list[fr.ReadSpec] = []
        receipts: list[fr.ReadReceipt] = []
        calls: list[int] = []
        for source_id in ("service", "replica"):
            plan = {**src.plan, "source": source_id}
            sample = {**src.sample, "role": "lead", "source": source_id}
            req, reading = facts(route, src.inventory, plan, sample)
            specs.extend(req.expected)
            pin = record(route, src.inventory, trial, plan, sample, 1)
            receipts.append(fr.ReadReceipt(pin, reading))
            batch = replace(req, expected=tuple(specs))
            items = tuple(receipts)
            with patch.object(
                a, "leadership_target", wraps=a.leadership_target
            ) as digest_claims:
                answer = fr.check_freshness(
                    trial.store,
                    batch,
                    lambda _: items,
                    verifier=trial.verifier,
                    production_verifier=authority,
                    freshness_verifier=VerifiedSource(src, batch, items),
                )
            assert answer == fr.FreshnessResult("allow", "complete", receipts=items)
            calls.append(digest_claims.call_count)
        assert calls[0] > 0 and calls[0] == calls[1]


@pytest.mark.parametrize(("stage", "subject"), READ_KINDS)
def test_read_outcome_table(cases: Cases, stage: d.Stage | None, subject: str) -> None:
    """Every stage and subject must declare what a healthy reading can prove."""
    # A new subject in the checker must get an explicit policy here.
    reasons: dict[tuple[d.Stage | None, str], str] = {
        (None, "read"): "failed",
        (None, "runtime"): "stale-process",
        (None, "capability"): "stale-process",
        ("written", "artifact"): "failed",
        ("checked", "test"): "failed",
        ("checked", "gate"): "failed",
        ("checked", "walkthrough"): "failed",
        ("reviewed", "review"): "failed",
        ("live", "deployment"): "failed",
    }
    assert reasons.keys() == set(READ_KINDS)
    reason = reasons[stage, subject]
    # Successful tuples in request, recording, outcome, probe order.
    valid = {
        (None, None, None, "observed"),
        ("denied", "denied", "denied", "observed")
        if reason == "stale-process"
        else (None, None, None, None),
    }
    rows = steps(cases)
    rows[0].update(stage=stage, subject=subject)
    rows[0]["read"].update(stage=stage, subject=subject)
    errors = (None, "denied", "different")
    probes = (None, "observed", "unmeasured")
    failures: list[str] = []
    with source("example", rows) as src:
        plan, sample = src.plan, src.sample
        for recorded, actual, probe in product(errors, errors, probes):
            src.sample = dict(sample, expected_error=recorded, probe=probe)
            if actual is not None:
                src.sample["error"] = actual
            src.pin = record(
                src.request,
                src.inventory,
                src.trial,
                plan,
                src.sample,
                src.pin.revision + 1,
            )
            for requested, history in product((None, "denied"), (False, True)):
                src.plan = dict(
                    plan,
                    expected_error=requested,
                    operation="report" if history else "verify",
                    turn=2 if history else 1,
                )
                if requested and reason == "failed":
                    want = Decision("hold", "request")
                elif (requested, recorded, actual, probe) in valid:
                    want = (
                        Decision(
                            "report",
                            observed=(digest("a"), digest("b")),
                            measured=stamp(7),
                            status="historical",
                        )
                        if history
                        else ALLOW
                    )
                else:
                    want = Decision("hold", reason)
                got = decide(src)
                if got != want:
                    failures.append(
                        f"{requested=} {recorded=} {actual=} {probe=} {history=} "
                        f"wanted {want.verdict}/{want.status}/{want.reason}, "
                        f"got {got.verdict}/{got.status}/{got.reason}"
                    )
    assert not failures, f"{len(failures)} mismatches\n" + "\n".join(failures)


@pytest.mark.parametrize("quotation", [False, True])
def test_report_rejects_unneeded_grant(cases: Cases, quotation: bool) -> None:
    with source("acme", steps(cases, "04.n.no-grant")) as src:
        trial = src.trial
        grant, authority = targets.approve(trial, src.inventory, src.request)
        original = src.request
        src.request = replace(original, grant="quotation" if quotation else grant)
        assert decide(src) == dated(
            "read-no-grant" if quotation else "read-grant-unverified"
        )
        # A trusted policy revision removes the last production contact.
        rows = tuple(replace(row, production=False) for row in targets.ROWS[:2])
        src.inventory = targets.inventory(trial, rows, 2)
        src.plan["production"] = False
        src.pin = record(original, src.inventory, trial, src.plan, src.sample, 2)
        pre = targets.preflight(trial, src.inventory, src.request, authority)
        assert (pre.verdict, pre.reason) == ("hold", "unexpected-grant")
        # A redundant grant must not mask a project mismatch or change issuance.
        with f.scope_fixture("example", action="read", targets=(targets.ONE,)) as other:
            wrong = targets.preflight(other, src.inventory, src.request, authority)
        with pytest.raises(HarnessError) as issue:
            t.target_intent(src.request, src.inventory, targets.MINUTE)
        assert (wrong.verdict, wrong.reason, issue.value.code) == (
            "hold",
            "wrong-project",
            "target_invalid_grant",
        )
        got = decide(src)
        src.request = original
        assert (
            targets.preflight(trial, src.inventory, original, None).verdict == "allow"
        )
        assert decide(src) == dated(None)
        assert not authority.calls and not src.contacts and not src.opens.attempts
        assert got == Decision("hold", "unexpected-grant")
        assert src.checks == 2  # Only the two valid reports needed local evidence.
