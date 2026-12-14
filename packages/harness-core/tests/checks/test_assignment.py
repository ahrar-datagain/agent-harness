"""Synthetic dispatches only. The counting sink never starts an actual assignee."""

import datetime as dt
import hashlib
import json
import os
import re
import select
import signal
import subprocess
import sys
from collections.abc import Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from typing import Any, cast, get_args
from unittest.mock import patch

import pytest

from harness_core import clock, journal, leak, matrix, paths
from harness_core import decisions as d
from harness_core.checks import assignment as a
from harness_core.errors import HarnessError


def digest(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


TENANT, ACME, EXAMPLE = map(digest, ("tenant", "acme", "example"))
UNIT, GROUP, RUN = map(digest, ("unit", "group", "run"))
VENUE, RELEASE, POLICY = map(digest, ("venue", "release", "policy"))
LEAD, DEPUTY, OTHER = map(digest, ("lead", "deputy", "other"))
DEST = digest("candidate")
OWNER = digest("owner")
STAMP = clock.utc_stamp(0)
ORIGIN = d.Provenance("policy", POLICY, digest("source"), OWNER, "person", RUN)
IDS = {
    "16.r.other",
    "16.r.venue",
    "16.r.two-launches",
    "16.r.old-lead",
    "16.g.current",
    "16.g.authorized-transfer",
    "16.n.replay",
    "16.n.consult",
}


def store(root: Path, project: str = ACME) -> d.DecisionStore:
    return d.DecisionStore(
        paths.resolve({"HOME": str(root)}),
        TENANT,
        project,
        clock=clock.ManualClock(0),
        tz=dt.UTC,
        denylist=leak.Denylist.parse(""),
    )


def leadership(actor: str = LEAD, generation: int = 1, project: str = ACME) -> d.Event:
    key = d.DecisionKey(
        TENANT, project, project, "assign", generation, digest(f"{actor}-{generation}")
    )
    scope = d.Scope(
        policy_version=1,
        workflow=digest("workflow"),
        actor=actor,
        role="lead",
        lead=actor,
        allowed=("assign", "transfer", "send", "read", "verify"),
        targets=(project,),
        conditions=(),
        exclusions=(),
        expires=clock.utc_stamp(86400 * 10**9),
    )
    return d.Event(
        d.RecordRef(key, "scope", digest("lead")),
        key.input_digest[:32],
        generation,
        ORIGIN,
        scope,
    )


def setup_store(root: Path) -> tuple[d.DecisionStore, d.VersionRef]:
    s = store(root)
    return s, s.append(leadership(), expected_revision=0).version


def observation(
    parent: d.VersionRef,
    destination: str = DEST,
    *,
    unit: str = UNIT,
    role: d.Role = "writer",
    sequence: int = 1,
    phase: str = "reserved",
) -> d.Event:
    """Raw store vector. Deliberate faults can vary one field before publication."""
    key = replace(
        parent.ref.key,
        unit=unit,
        input_digest=digest(f"{unit}-{role}-{destination}-{sequence}-{phase}"),
    )
    unknown = phase == "unresolved"
    body = d.Observation(
        parent,
        "assignment",
        RELEASE,
        VENUE,
        "local",
        "private",
        role,
        STAMP,
        d.ObservationStatus.DEGRADED if unknown else d.ObservationStatus.OK,
        d.Coverage(1, 0 if unknown else 1),
        ("unknown_capability",) if unknown else (),
        assignment=d.Assignment.from_dict(
            {"role": role, "phase": phase, "destination": destination}
        ),
    )
    return d.Event(
        d.RecordRef(key, "observation", digest(role)),
        key.input_digest[:32],
        sequence,
        replace(
            ORIGIN,
            source="recorder",
            role="lead" if phase == "reserved" else "recorder",
        ),
        body,
    )


def slot(s: d.DecisionStore, unit: str = UNIT, role: str = "writer") -> d.View:
    return s.read_family(unit, "assign", "observation", digest(role), timeout_s=0)


def sink(root: Path, destination: str) -> None:
    with (root / "effects").open("ab", buffering=0) as out:
        assert out.write(destination.encode() + b"\n") == 65


def effects(root: Path) -> list[str]:
    path = root / "effects"
    return path.read_text().splitlines() if path.exists() else []


def test_slice() -> None:
    data = json.loads(files(matrix).joinpath("inputs/2b-16.json").read_bytes())
    assert set(data) == IDS
    rows = {c.id: c for c in matrix.corpus() if c.id in IDS}
    assert rows.keys() == IDS
    assert {row.project for row in rows.values()} == {"acme", "example"}
    for key, row in rows.items():
        assert row.proposals == (16,)
        assert tuple(data[key]) == row.payload_by_proposal[16]
        assert all("verdict" not in step and "reason" not in step for step in data[key])
    report = matrix.run_matrix({})
    assert not report.issues and not report.executed and not report.ready
    assert {(key, 16) for key in IDS} <= report.pending


def test_identity_control(tmp_path: Path) -> None:
    """Case 7. A real, recognized lead can belong to the wrong project."""
    acme, current = setup_store(tmp_path)
    other = store(tmp_path, EXAMPLE)
    wrong = other.append(
        leadership(OTHER, project=EXAMPLE), expected_revision=0
    ).version
    assert (
        other.check_current(wrong).status
        == acme.check_current(current).status
        == "current"
    )
    for i in range(4):
        # Planted error: recognizing the sender is the entire preflight.
        if other.check_current(wrong).status == "current":
            sink(tmp_path, digest(f"candidate-{i}"))
    print("identity only, foreign launches:", len(effects(tmp_path)))
    assert len(set(effects(tmp_path))) == 4


def test_replay_control(tmp_path: Path) -> None:
    s, parent = setup_store(tmp_path)
    event = observation(parent)
    checks = [(parent.ref.family, parent.revision)]
    first = s.append(event, expected_revision=0, preconditions=checks)
    sink(tmp_path, DEST)
    s.append(leadership(OTHER, 2), expected_revision=1)
    replay = s.append(
        replace(event, event_id="e" * 32), expected_revision=0, preconditions=checks
    )
    assert replay == replace(first, replayed=True)
    view = slot(s)
    assert view.status == "invalidated" and view.version == first.version
    assert view.record == event.body and view.sequence == 1
    # Planted error: every receipt is treated as permission to launch.
    if replay.version == first.version:
        sink(tmp_path, DEST)
    print(
        "receipt only, effects:", len(effects(tmp_path)), "current status:", view.status
    )
    assert len(effects(tmp_path)) == 2


def test_timeout_control(tmp_path: Path) -> None:
    s, parent = setup_store(tmp_path)
    checks = [(parent.ref.family, parent.revision)]
    s.append(observation(parent), expected_revision=0, preconditions=checks)
    sink(tmp_path, DEST)
    s.append(
        observation(parent, phase="unresolved", sequence=2),
        expected_revision=1,
        preconditions=checks,
    )
    # A caller with the latest revision could still treat a timeout as a vacancy.
    next_destination = digest("replacement")
    s.append(
        observation(parent, next_destination, sequence=3),
        expected_revision=2,
        preconditions=checks,
    )
    sink(tmp_path, next_destination)
    print("CAS without a phase check, effects after timeout:", len(effects(tmp_path)))
    assert effects(tmp_path) == [DEST, next_destination]


def test_group_control(tmp_path: Path) -> None:
    s, parent = setup_store(tmp_path)
    # A watcher keyed by individual writer unit bypasses the common group slot.
    for unit in (UNIT, digest("second")):
        s.append(
            observation(parent, unit, unit=unit, role="watcher"), expected_revision=0
        )
        sink(tmp_path, unit)
    print("unit-keyed watchers in one group:", len(effects(tmp_path)))
    assert (
        len(set(effects(tmp_path))) == 2
        and slot(s, GROUP, "watcher").status == "missing"
    )


def barrier() -> None:
    print("ready", flush=True)
    assert select.select([sys.stdin], [], [], 20)[0]
    assert sys.stdin.buffer.read(1) == b"x"


def worker_parent(s: d.DecisionStore) -> d.VersionRef:
    # A zero-time poll can see SQLite recovery when the other worker closes
    # its reader. Take one snapshot before racing the actual writes.
    expected = leadership().ref
    lead, opening = s.check_many(
        (expected.family, d.Family(UNIT, "assign", "observation", digest("writer")))
    )
    assert lead.status == "current" and lead.version and lead.version.ref == expected
    assert opening == d.View("missing")
    return lead.version


def test_worker_preflight_uses_one_bounded_snapshot(tmp_path: Path) -> None:
    import sqlite3

    s, expected = setup_store(tmp_path)
    with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connections:
        assert worker_parent(s) == expected
    connections.assert_called_once()
    assert connections.call_args.kwargs["timeout"] > 0


def worker(root: Path, mode: str, index: int) -> None:
    s = store(root)
    parent = worker_parent(s)
    destination = DEST if index == 0 else digest("second")
    checks = [(parent.ref.family, parent.revision)]
    event = observation(parent, destination)
    if mode == "interrupted":
        import sqlite3

        connect = sqlite3.connect

        class Paused(sqlite3.Connection):
            def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
                if sql == "COMMIT":
                    assert self.in_transaction
                    barrier()
                return super().execute(sql, parameters)

        def open_db(*args: Any, **kw: Any) -> sqlite3.Connection:
            return connect(*args, **kw, factory=Paused)

        with patch.object(sqlite3, "connect", open_db):
            s.append(event, expected_revision=0, preconditions=checks)
        return
    if mode == "product":
        from harness_core.checks import assignment

        append = s.append

        def wait_before_append(item: d.Event, **kwargs: Any) -> d.Receipt:
            assert item.ref.family == event.ref.family
            assert (
                list(kwargs["preconditions"]) == checks
                and kwargs["expected_revision"] == 0
            )
            barrier()
            return append(item, **kwargs)

        with patch.object(s, "append", wait_before_append):
            result = assignment.reserve_assignment(
                s, request(parent, destination), verifier=Verifier()
            )
        if result.verdict == "hold":
            assert not result.launch and result.receipt is None
            print("held")
            return
        assert result.receipt and result.launch == (not result.receipt.replayed)
        receipt = result.receipt
        if result.launch:
            current = assignment.check_current_assignment(
                s,
                request(parent, destination),
                receipt.version,
                verifier=Verifier(),
                receipt=receipt,
            )
            assert current.verdict == "allow"
    else:
        if mode == "candidate":
            # Fault: both writers see a different family even with identical unit and role.
            event = replace(event, ref=replace(event.ref, record_id=destination))
        barrier()
        try:
            receipt = s.append(event, expected_revision=0, preconditions=checks)
        except HarnessError as exc:
            assert exc.code == "decision_conflict"
            print("held")
            return
    if mode == "candidate":
        barrier()  # Wait for both commits before checking the two wrong slots.
    if receipt.replayed:
        print("replay")
        return
    if mode != "product":
        assert all(
            v.status == "current" for v in s.check_many((parent, receipt.version))
        )
    sink(root, destination)
    print("fresh")


@contextmanager
def contenders(
    root: Path, mode: str, *indexes: int
) -> Generator[list[subprocess.Popen[bytes]]]:
    children: list[subprocess.Popen[bytes]] = []
    try:
        for index in indexes:
            children.append(
                subprocess.Popen(
                    [sys.executable, "-B", __file__, mode, str(root), str(index)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    start_new_session=True,
                )
            )
        for child in children:
            assert child.stdout and select.select([child.stdout], [], [], 15)[0]
            assert child.stdout.readline() == b"ready\n"
        yield children
    finally:
        for child in children:
            if child.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
        for child in children:
            child.wait(timeout=5)
            if child.stdin:
                child.stdin.close()
            if child.stdout:
                child.stdout.close()


def finish(
    children: list[subprocess.Popen[bytes]], *, both_committed: bool = False
) -> list[str]:
    for child in children:
        assert child.stdin
        child.stdin.write(b"x")
        child.stdin.flush()
    if both_committed:
        for child in children:
            assert child.stdout and select.select([child.stdout], [], [], 15)[0]
            assert child.stdout.readline() == b"ready\n"
        for child in children:
            assert child.stdin
            child.stdin.write(b"x")
            child.stdin.flush()
    results = [p.communicate(timeout=20)[0].decode().strip() for p in children]
    assert all(p.returncode == 0 for p in children)
    return sorted(results)


@pytest.mark.parametrize(
    ("mode", "second"), [("candidate", 1), ("family", 1), ("family", 0)]
)
def test_race_control(tmp_path: Path, fs_type: str, mode: str, second: int) -> None:
    setup_store(tmp_path)
    with contenders(tmp_path, mode, 0, second) as children:
        results = finish(children, both_committed=mode == "candidate")
    report = store(tmp_path).verify()
    assert not report.problems
    actual = effects(tmp_path)
    print(
        mode,
        "same delivery" if second == 0 else "different candidates",
        results,
        "effects:",
        len(actual),
        "committed positions:",
        report.through,
    )
    if mode == "candidate":
        assert results == ["fresh", "fresh"]
        assert set(actual) == {DEST, digest("second")} and report.through == 3
    else:
        assert results == ["fresh", "held" if second else "replay"]
        assert len(actual) == 1 and report.through == 2
        head = slot(store(tmp_path))
        assert isinstance(head.record, d.Observation) and head.record.assignment
        assert head.record.assignment.destination == actual[0]


def test_transfer_control(tmp_path: Path) -> None:
    s, old = setup_store(tmp_path)
    with contenders(tmp_path, "family", 0) as children:
        s.append(leadership(OTHER, 2), expected_revision=1)
        assert finish(children) == ["held"]
    assert s.check_current(old).status == "invalidated"
    assert not effects(tmp_path) and slot(s).status == "missing"
    print("transfer during preflight: stale CAS refused, effects: 0")


def test_competing_transfers_control(tmp_path: Path) -> None:
    s, old = setup_store(tmp_path)
    wait = Barrier(2, timeout=10)

    def transfer(actor: str) -> str:
        assert s.check_current(old).status == "current"
        wait.wait()
        try:
            s.append(leadership(actor, 2), expected_revision=old.revision)
        except HarnessError as exc:
            assert exc.code == "decision_conflict"
            return "held"
        return "fresh"

    with ThreadPoolExecutor(2) as pool:
        results = sorted(pool.map(transfer, (OTHER, DEPUTY), timeout=20))
    assert results == ["fresh", "held"] and s.verify().through == 2
    assert s.check_current(old).status == "invalidated"
    print("two handovers on the same revision:", results)


def test_late_confirmation_control(tmp_path: Path) -> None:
    s, parent = setup_store(tmp_path)
    pending = s.append(
        observation(parent, phase="unresolved"), expected_revision=0
    ).version
    with ThreadPoolExecutor(1) as pool:
        wait = Barrier(2, timeout=10)

        def confirm() -> None:
            late = observation(parent, sequence=2, phase="confirmed")
            assert slot(s).version == pending
            wait.wait()
            wait.wait()
            s.append(late, expected_revision=pending.revision)

        old = pool.submit(confirm)
        wait.wait()
        s.append(observation(parent, sequence=2, phase="released"), expected_revision=1)
        new = s.append(
            observation(parent, digest("new"), sequence=3), expected_revision=2
        )
        wait.wait()
        with pytest.raises(HarnessError, match="decision_conflict"):
            old.result(timeout=10)
    assert slot(s).version == new.version
    print(
        "delayed confirmation after release and replacement: original version refused"
    )


def test_overlapping_snapshot(tmp_path: Path) -> None:
    s, _ = setup_store(tmp_path)
    with contenders(tmp_path, "interrupted", 0):
        live = slot(s)
    crashed = slot(s)
    assert live == crashed == d.View("missing")
    assert s.verify().through == 1 and not effects(tmp_path)


class Verifier:
    """Synthetic authority, independent of the file-backed observations."""

    def __init__(self, answer: bool | Exception = True) -> None:
        self.answer = answer
        self.calls: list[tuple[d.VersionRef, str, d.Role, d.Action, str, str]] = []

    def verify(
        self,
        scope: d.VersionRef,
        *,
        actor: str,
        role: d.Role,
        action: d.Action,
        target: str,
        run: str,
    ) -> bool:
        self.calls.append((scope, actor, role, action, target, run))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def binding(parent: d.VersionRef, actor: str = LEAD) -> dict[str, object]:
    return dict(
        tenant=TENANT,
        environment=VENUE,
        project=parent.ref.key.project,
        lead=actor,
        deputy=DEPUTY,
        generation=parent.ref.key.scope_revision,
        leadership=parent.to_dict(),
        source_digest=ORIGIN.source_digest,
    )


def request(
    parent: d.VersionRef,
    destination: str = DEST,
    *,
    unit: str = UNIT,
    actor: str = LEAD,
    owner: str = LEAD,
    environment: str = VENUE,
    deputy: str | None = DEPUTY,
) -> a.Request:
    from harness_core.checks import assignment

    project = parent.ref.key.project
    row = dict(binding(parent, owner), environment=environment, deputy=deputy)
    routes = assignment.RouteConfig.from_dict({"version": 1, "bindings": [row]})
    claims = assignment.Claims(
        tenant=TENANT,
        project=project,
        unit=unit,
        group=GROUP,
        revision=1,
        resources=(assignment.Resource(digest("shared"), TENANT, project, unit),),
    )
    event = leadership(owner, parent.ref.key.scope_revision, project)
    assert isinstance(event.body, d.Scope)
    return assignment.Request(
        routes=routes,
        leadership=d.View(
            "current", event.body, parent, event.sequence, event.provenance
        ),
        claims=claims,
        actor=actor,
        actor_role="lead",
        run=RUN,
        environment=environment,
        destination=destination,
        unit=unit,
        role="writer",
        operation="launch",
        generation=parent.ref.key.scope_revision,
        release_id=RELEASE,
        observed_at=STAMP,
        expected_revision=0,
        sequence=1,
        event_id=digest(unit + destination)[:32],
    )


def held(result: a.Result) -> None:
    assert result.verdict == "hold" and result.reason and result.remedy
    assert not result.launch


def test_effect_requires_fresh_receipt_and_matching_input(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    req = request(parent)
    proof = Verifier()
    first = assignment.reserve_assignment(s, req, verifier=proof)
    assert first.launch and first.receipt
    v = first.receipt.version
    held(assignment.check_current_assignment(s, req, v, verifier=proof))
    for fresh in (
        req,
        replace(req, claims=replace(req.claims, revision=2)),
        replace(req, release_id=digest("new")),
        replace(req, event_id=digest("new")[:32]),
        replace(req, observed_at=clock.utc_stamp(1_000_000_000)),
    ):
        result = assignment.check_current_assignment(
            s, fresh, v, verifier=proof, receipt=first.receipt
        )
        assert (result.verdict == "allow") == (fresh is req)
    retry = assignment.reserve_assignment(s, req, verifier=proof)
    assert retry.receipt and retry.receipt.replayed
    replayed = assignment.check_current_assignment(
        s, req, v, verifier=proof, receipt=retry.receipt
    )
    held(replayed)
    assert replayed.reason == "duplicate-effect"
    for stale in (
        replace(req, destination=digest("new")),
        replace(req, observed_at=clock.utc_stamp(1_000_000_000)),
    ):
        held(assignment.reserve_assignment(s, stale, verifier=proof))
    assert slot(s).version == v


def test_foreign_lead(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    other = store(tmp_path, EXAMPLE)
    other.append(leadership(OTHER, project=EXAMPLE), expected_revision=0)
    for i in range(4):
        unit = digest(f"unit-{i}")
        req = request(parent, digest(f"candidate-{i}"), unit=unit, actor=OTHER)
        result = assignment.reserve_assignment(s, req, verifier=Verifier())
        if result.launch:
            sink(tmp_path, req.destination)
        held(result)
        assert result.reason == "other" and slot(s, unit).status == "missing"
    assert not effects(tmp_path)
    assert assignment.reserve_assignment(s, request(parent), verifier=Verifier()).launch


def test_authority_and_claims(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    req = request(parent)
    claims = req.claims
    resource = claims.resources[0]
    for bad in (
        replace(req, actor=OTHER),
        replace(req, environment=digest("remote")),
        replace(req, actor=DEPUTY),
        replace(req, actor_role="deputy"),
        replace(req, generation=2),
        replace(req, unit=digest("wrong")),
        replace(req, claims=replace(claims, project=EXAMPLE)),
        replace(req, claims=replace(claims, tenant=digest("neighbor"))),
        replace(req, claims=replace(claims, resources=())),
        replace(
            req,
            claims=replace(
                claims, resources=(resource, replace(resource, project=EXAMPLE))
            ),
        ),
        replace(
            req,
            claims=replace(claims, resources=(replace(resource, unit=digest("else")),)),
        ),
        replace(req, operation="follow_up"),
        replace(req, operation="steer"),
        replace(req, operation="replace"),
    ):
        held(assignment.reserve_assignment(s, bad, verifier=Verifier()))
    for verifier in (None, Verifier(False), Verifier(RuntimeError("private"))):
        held(assignment.reserve_assignment(s, req, verifier=verifier))
    deputy = replace(req, actor=DEPUTY, actor_role="deputy")
    held(assignment.reserve_assignment(s, deputy, verifier=Verifier(False)))
    for invalid in (replace(req, observed_at="invalid"), replace(req, observed_at="")):
        held(assignment.check_assignment(invalid, verifier=Verifier()))
    assert slot(s).status == "missing"
    grant = Verifier()
    decision = assignment.reserve_assignment(s, deputy, verifier=grant)
    assert decision.launch and decision.receipt
    assert (
        assignment.check_current_assignment(
            s,
            deputy,
            decision.receipt.version,
            verifier=Verifier(),
            receipt=decision.receipt,
        ).verdict
        == "allow"
    )
    assert len(grant.calls) == 1
    pin, sender, role, action, target, run = grant.calls[0]
    assert (pin, sender, role, action, run) == (parent, DEPUTY, "deputy", "assign", RUN)
    assert target and len(target) == 64


def test_planning_claims(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    _, pin = setup_store(tmp_path)
    req = request(pin)
    claims = req.claims
    resource = claims.resources[0]
    assert assignment.check_claims(claims) == assignment.Result("allow")
    for bad in (
        replace(claims, resources=()),
        replace(claims, revision=True),
        replace(claims, revision=0),
        replace(claims, group="invalid"),
        replace(claims, unit=""),
        replace(claims, tenant=""),
        replace(claims, project=""),
        replace(claims, resources=(replace(resource, ref="invalid"),)),
        replace(claims, resources=(resource, replace(resource, tenant=EXAMPLE))),
        replace(claims, resources=(resource, replace(resource, project=EXAMPLE))),
        replace(claims, resources=(resource, replace(resource, unit=GROUP))),
    ):
        result = assignment.check_claims(bad)
        held(result)
        assert not result.receipt
        auth = Verifier()
        held(assignment.check_assignment(replace(req, claims=bad), verifier=auth))
        assert not auth.calls


@pytest.mark.parametrize(
    "fault",
    ["deputy", "other", "claims", "project", "invalidated", "gap", "verify", "action"],
)
def test_planning_lead_holds(tmp_path: Path, fault: str) -> None:
    from harness_core.checks import assignment

    s, pin = setup_store(tmp_path)
    req = request(pin)
    (view,) = s.check_many((pin,))
    scope = view.record
    assert isinstance(scope, d.Scope)
    actor, claims, routes = LEAD, req.claims, req.routes
    action: d.Action = "verify"
    if fault == "deputy":
        actor = DEPUTY
    elif fault == "other":
        actor = OTHER
    elif fault == "claims":
        claims = replace(
            claims, resources=(replace(claims.resources[0], project=EXAMPLE),)
        )
    elif fault == "project":
        # The same actor really does lead both projects. The snapshot is for just one.
        other = store(tmp_path, EXAMPLE)
        second = other.append(leadership(project=EXAMPLE), expected_revision=0).version
        routes = assignment.RouteConfig.from_dict(
            {
                "version": 1,
                "bindings": [binding(pin), dict(binding(second), project=EXAMPLE)],
            }
        )
        claims = replace(
            claims,
            project=EXAMPLE,
            resources=(replace(claims.resources[0], project=EXAMPLE),),
        )
        assert assignment.check_claims(claims).verdict == "allow"
    elif fault == "invalidated":
        s.append(leadership(OTHER, 2), expected_revision=1)
        (view,) = s.check_many((pin,))
        assert view.status == "invalidated"
    elif fault == "gap":
        view = replace(view, status="gap", gaps=("busy",))
    elif fault == "verify":
        view = replace(view, record=replace(scope, allowed=("assign",)))
    else:
        action = "plan"
        assert action not in scope.allowed
    result = assignment.check_leadership(
        view, routes, claims, environment=VENUE, actor=actor, action=action
    )
    held(result)
    assert result.receipt is None
    if fault == "gap":
        assert (result.reason, result.remedy) == ("busy", d.GAP_REMEDIES["busy"])
    assert slot(s).status == "missing"


def test_planning_lead_uses_supplied_snapshot(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, pin = setup_store(tmp_path)
    req = request(pin)
    (view,) = s.check_many((pin,))
    scope = view.record
    assert isinstance(scope, d.Scope)

    def check(
        snapshot: d.View,
        claims: assignment.Claims = req.claims,
        environment: str = VENUE,
    ) -> assignment.Result:
        return assignment.check_leadership(
            snapshot,
            req.routes,
            claims,
            environment=environment,
            actor=LEAD,
            action="verify",
        )

    with (
        patch.object(d.DecisionStore, "check_many", side_effect=AssertionError),
        patch.object(d.DecisionStore, "read_family", side_effect=AssertionError),
        patch.object(d.DecisionStore, "append", side_effect=AssertionError),
        patch.object(os, "open", side_effect=AssertionError),
    ):
        for size in (1, 1000):
            resources = tuple(
                replace(req.claims.resources[0], ref=digest(str(i)))
                for i in range(size)
            )
            claims = replace(req.claims, resources=resources)
            with patch.object(
                assignment.RouteConfig, "lookup", wraps=req.routes.lookup
            ) as select:
                assert assignment.check_claims(claims) == assignment.Result("allow")
                assert check(view, claims) == assignment.Result("allow")
                select.assert_called_once_with(TENANT, VENUE, ACME)
        for bad in (
            d.View("missing"),
            d.View("held"),
            replace(view, version=None),
            replace(view, record=None),
            replace(view, provenance=None),
            replace(view, record=replace(scope, role="writer")),
            replace(view, record=replace(scope, actor=DEPUTY)),
            replace(view, record=replace(scope, lead=DEPUTY)),
            replace(view, record=replace(scope, targets=(EXAMPLE,))),
            replace(view, provenance=replace(ORIGIN, source="file")),
            replace(view, provenance=replace(ORIGIN, source_digest=digest("wrong"))),
        ):
            held(check(bad))
        held(check(view, environment=digest("remote")))
    assert slot(s).status == "missing" and s.verify().through == 1


def test_scope_and_handover_preflight(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    req = request(parent)
    proof = Verifier()
    scope = req.leadership.record
    assert isinstance(scope, d.Scope)
    wrong = replace(scope, targets=(EXAMPLE,))
    for view in (
        d.View("missing"),
        d.View("held"),
        d.View("invalidated"),
        d.View("gap", gaps=("busy",)),
        replace(req.leadership, record=wrong),
        replace(
            req.leadership, provenance=replace(ORIGIN, source_digest=digest("wrong"))
        ),
    ):
        held(assignment.check_assignment(replace(req, leadership=view), verifier=proof))
    grant = leadership(OTHER, 2)
    transfer = replace(
        req,
        operation="transfer",
        expected_revision=1,
        destination=OTHER,
        sequence=2,
        event_id=grant.event_id,
    )
    for bad in (
        replace(transfer, destination=DEPUTY),
        replace(transfer, expected_revision=0),
        replace(transfer, event_id=req.event_id),
    ):
        held(assignment.check_assignment(bad, verifier=proof, successor=grant))
    assert not proof.calls
    assert (
        assignment.check_assignment(transfer, verifier=proof, successor=grant).verdict
        == "allow"
    )
    assert proof.calls[-1][3] == "transfer"
    assert s.check_current(parent).status == "current"


def test_private_schema(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    _, parent = setup_store(tmp_path)
    entry = binding(parent)
    planted = "synthetic" + "private"
    for wire in (
        {"version": 2, "bindings": [entry]},
        {"version": 1, "bindings": [entry, entry]},
        {"version": 1, "bindings": [entry, dict(entry, environment=digest("remote"))]},
        {"version": 1, "bindings": [dict(entry, extra=planted)]},
        {"version": 1, "bindings": [dict(entry, deputy=LEAD)]},
        {"version": 1, "bindings": [dict(entry, generation=True)]},
        {"version": 1, "bindings": [dict(entry, project=EXAMPLE)]},
        {"version": 1, "bindings": [dict(entry, lead=planted)]},
        {"version": 1, "bindings": [{k: v for k, v in entry.items() if k != "lead"}]},
    ):
        with pytest.raises(HarnessError) as err:
            assignment.RouteConfig.from_dict(wire)
        assert planted not in str(err.value)


def test_verification_needs_explicit_terms(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    req = request(parent)
    pin = s.append(observation(parent), expected_revision=0).version
    narrow = req.leadership.record
    assert isinstance(narrow, d.Scope)
    req = replace(
        next_event(req, pin, "follow"),
        leadership=replace(req.leadership, record=replace(narrow, allowed=("assign",))),
    )
    held(
        assignment.reconcile_assignment(
            s, req, evidence(pin, "absent"), verifier=Verifier()
        )
    )
    assert slot(s).version == pin


def test_grant_for_one_intent_cannot_authorize_another(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    _, parent = setup_store(tmp_path)
    req = request(parent)
    grant = assignment.assignment_intent(req)
    assert isinstance(grant, assignment.AssignmentIntent)
    expected = grant.target

    class Exact:
        def verify(
            self,
            scope: d.VersionRef,
            *,
            actor: str,
            role: d.Role,
            action: d.Action,
            target: str,
            run: str,
        ) -> bool:
            return (scope, actor, role, action, target, run) == (
                parent,
                LEAD,
                "lead",
                "assign",
                expected,
                RUN,
            )

    verifier = Exact()
    assert assignment.check_assignment(req, verifier=verifier).verdict == "allow"
    for other in (
        replace(req, destination=digest("other")),
        replace(req, role="watcher"),
        replace(req, role="reviewer"),
        replace(req, operation="steer"),
        replace(req, claims=replace(req.claims, revision=2)),
        replace(req, claims=replace(req.claims, group=digest("other"))),
        replace(req, release_id=digest("other")),
    ):
        held(assignment.check_assignment(other, verifier=verifier))


def test_consultation(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    req = replace(
        request(parent, actor=OTHER), operation="consult", actor_role="reader"
    )
    held(assignment.reserve_assignment(s, req, verifier=Verifier(False)))
    auth = Verifier()
    answer = assignment.reserve_assignment(s, req, verifier=auth)
    assert answer.verdict == "allow" and not answer.launch and answer.receipt is None
    assert len(auth.calls) == 1 and auth.calls[0][3] == "read"
    for op in ("launch", "steer", "follow_up", "replace"):
        held(
            assignment.reserve_assignment(s, replace(req, operation=op), verifier=auth)
        )
    assert slot(s).status == "missing" and s.verify().through == 1


def evidence(
    pin: d.VersionRef, outcome: a.Resolution, destination: str = DEST
) -> a.Reconciliation:
    from harness_core.checks import assignment

    return assignment.Reconciliation(
        attempt=pin,
        destination=destination,
        outcome=outcome,
        source=d.Provenance(
            "recorder",
            digest("adapter"),
            digest(outcome),
            digest("service"),
            "recorder",
            RUN,
        ),
    )


def next_event(req: a.Request, pin: d.VersionRef, name: str) -> a.Request:
    return replace(
        req,
        event_id=digest(name)[:32],
        expected_revision=pin.revision,
        sequence=pin.revision + 1,
    )


def test_scope_difference() -> None:
    scope = leadership().body
    assert isinstance(scope, d.Scope)
    overlap = replace(scope, targets=(ACME, EXAMPLE), exclusions=(ACME, OTHER))
    assert type(overlap.effective) is frozenset
    assert overlap.effective == {EXAMPLE}
    assert scope.effective == {ACME}
    assert "effective" not in overlap.to_dict()


@pytest.mark.parametrize("exclude", ["current", "successor", "unrelated"])
def test_excluded_leadership(tmp_path: Path, exclude: str) -> None:
    def grant(actor: str, generation: int, which: str) -> d.Event:
        event = leadership(actor, generation)
        assert isinstance(event.body, d.Scope)
        excluded = ACME if which == exclude else EXAMPLE
        return replace(event, body=replace(event.body, exclusions=(excluded,)))

    s = store(tmp_path)
    parent = s.append(grant(LEAD, 1, "current"), expected_revision=0).version
    req = replace(request(parent), leadership=s.check_current(parent))
    proof = Verifier()
    planning = a.check_leadership(
        req.leadership,
        req.routes,
        req.claims,
        environment=VENUE,
        actor=LEAD,
        action="verify",
    )
    preflight = a.check_assignment(req, verifier=proof)
    reservation = a.reserve_assignment(s, req, verifier=proof)
    successor = grant(OTHER, 2, "successor")
    handover = replace(
        req,
        operation="transfer",
        destination=OTHER,
        expected_revision=1,
        event_id=successor.event_id,
        sequence=successor.sequence,
    )
    before = len(proof.calls)
    transfer = a.transfer_leadership(s, handover, successor, verifier=proof)
    print(
        exclude,
        planning.verdict,
        preflight.verdict,
        "launch",
        reservation.launch,
        "transfer",
        transfer.verdict,
    )
    if exclude == "current":
        for result in (planning, preflight, reservation):
            held(result)
        assert not proof.calls and slot(s).status == "missing"
    else:
        assert planning.verdict == preflight.verdict == "allow" and reservation.launch
    if exclude == "unrelated":
        assert transfer.receipt and transfer.verdict == "allow"
    else:
        held(transfer)
        assert not transfer.receipt and len(proof.calls) == before
        assert s.check_current(parent).status == "current"


def test_file_slot_cannot_authorize_send_or_replacement(tmp_path: Path) -> None:
    s, parent = setup_store(tmp_path)
    req = request(parent)
    source = replace(ORIGIN, source="file", role="writer")
    confirmed = s.append(
        replace(observation(parent, phase="confirmed"), provenance=source),
        expected_revision=0,
    ).version
    follow = replace(next_event(req, confirmed, "follow"), operation="follow_up")
    send = a.check_current_assignment(s, follow, confirmed, verifier=Verifier())
    closed = s.append(
        replace(observation(parent, phase="released", sequence=2), provenance=source),
        expected_revision=1,
    ).version
    move = replace(
        next_event(req, closed, "replace"), operation="replace", destination=OTHER
    )
    again = a.reserve_assignment(s, move, verifier=Verifier())
    print("file confirmation", send.verdict, "file release launch", again.launch)
    held(send)
    held(again)
    assert not again.receipt and slot(s).version == closed


@pytest.mark.parametrize("phase", ["reserved", "unresolved", "confirmed", "released"])
def test_nonrecorder_role_cannot_change_occupancy(tmp_path: Path, phase: str) -> None:
    s, parent = setup_store(tmp_path)
    bad = replace(
        ORIGIN, source="recorder", role="recorder" if phase == "reserved" else "lead"
    )
    pin = s.append(
        replace(observation(parent, phase=phase), provenance=bad), expected_revision=0
    ).version
    req = next_event(request(parent), pin, "next")
    if phase == "released":
        outcome = a.reserve_assignment(
            s, replace(req, operation="replace"), verifier=Verifier()
        )
    else:
        outcome = a.reconcile_assignment(
            s, req, evidence(pin, "terminated"), verifier=Verifier()
        )
    held(outcome)
    assert not outcome.receipt and slot(s).version == pin


@pytest.mark.parametrize("operation", ["follow_up", "steer"])
def test_send_grant_binds_exact_slot(tmp_path: Path, operation: str) -> None:
    s, parent = setup_store(tmp_path)
    pin = s.append(observation(parent, phase="confirmed"), expected_revision=0).version
    req = replace(next_event(request(parent), pin, "send"), operation=operation)
    proof = Verifier()
    assert a.check_current_assignment(s, req, pin, verifier=proof).verdict == "allow"
    for other in (
        replace(pin, event_id="e" * 32),
        replace(pin, position=pin.position + 1),
        replace(
            pin, ref=replace(pin.ref, key=replace(pin.ref.key, input_digest=OTHER))
        ),
    ):
        held(a.check_current_assignment(s, req, other, verifier=proof))
    assert len({call[4] for call in proof.calls}) == 4
    intent = a.assignment_intent(req, slot=pin)
    assert isinstance(intent, a.AssignmentIntent)
    assert proof.calls[0] == (parent, LEAD, "lead", "send", intent.target, RUN)
    assert a.check_assignment(req, verifier=proof, slot=pin).verdict == "allow"
    for missing in (None, parent, replace(pin, revision=2)):
        held(a.check_assignment(req, verifier=proof, slot=missing))
    for key in (
        replace(pin.ref.key, tenant=OTHER),
        replace(pin.ref.key, project=OTHER),
        replace(pin.ref.key, scope_revision=2),
    ):
        wrong = replace(pin, ref=replace(pin.ref, key=key))
        held(a.check_assignment(req, verifier=proof, slot=wrong))
    held(a.check_assignment(request(parent), verifier=proof, slot=pin))
    assert len(proof.calls) == 5


def test_all_file_snapshot_and_untrusted_launch(tmp_path: Path) -> None:
    s, parent = setup_store(tmp_path)
    req = request(parent)
    result = a.reserve_assignment(s, req, verifier=Verifier())
    assert result.receipt
    pin = result.receipt.version
    lead, occupied = s.check_many((parent, pin))
    file_source = replace(ORIGIN, source="file")
    with patch.object(s, "append") as write:
        held(
            a.reserve_assignment(
                s,
                replace(req, leadership=replace(lead, provenance=file_source)),
                verifier=Verifier(),
            )
        )
        write.assert_not_called()
    for leader, worker in (
        (
            replace(lead, provenance=file_source),
            replace(occupied, provenance=file_source),
        ),
        (lead, replace(occupied, provenance=file_source)),
        (lead, replace(occupied, provenance=None)),
    ):
        with patch.object(s, "check_many", return_value=(leader, worker)):
            held(
                a.check_current_assignment(
                    s, req, pin, verifier=Verifier(), receipt=result.receipt
                )
            )


@pytest.mark.parametrize("role", ["writer", "watcher", "reviewer"])
def test_shared_slot(tmp_path: Path, role: d.Role) -> None:
    s, parent = setup_store(tmp_path)
    event = observation(
        parent, phase="confirmed", role=role, unit=UNIT if role == "writer" else GROUP
    )
    pin = s.append(event, expected_revision=0).version
    view = s.check_current(pin)

    def check(v: d.View, version: d.VersionRef = pin) -> a.Result:
        return a.check_slot(
            v,
            version,
            leadership=parent,
            unit=UNIT,
            group=GROUP,
            role=role,
            destination=DEST,
            environment=VENUE,
            release_id=RELEASE,
        )

    assert check(view) == a.Result("allow")
    assert isinstance(view.record, d.Observation) and view.record.assignment
    for bad in (
        replace(view, status="invalidated"),
        d.View("held"),
        d.View("missing"),
        replace(view, status="gap", gaps=("busy",)),
        replace(view, provenance=None),
        replace(view, provenance=replace(ORIGIN, source="file", role="recorder")),
        replace(view, provenance=replace(ORIGIN, source="recorder", role="writer")),
    ):
        held(check(bad))
    for fault in (
        replace(view.record, parent=replace(parent, position=999)),
        replace(view.record, release_id=OTHER),
        replace(view.record, runtime=OTHER),
        replace(
            view.record, assignment=replace(view.record.assignment, destination=OTHER)
        ),
        replace(
            view.record, assignment=replace(view.record.assignment, phase="released")
        ),
    ):
        held(check(replace(view, record=fault)))
    held(check(view, replace(pin, position=999)))
    other = replace(pin, ref=replace(pin.ref, key=replace(pin.ref.key, unit=OTHER)))
    held(check(replace(view, version=other), other))


def test_leadership_target_and_claims(tmp_path: Path) -> None:
    _, parent = setup_store(tmp_path)
    req = request(parent)
    c = req.claims

    def target(
        claims: a.Claims = c,
        routes: a.RouteConfig = req.routes,
        release: str = RELEASE,
        environment: str = VENUE,
    ) -> str:
        value = a.leadership_target(
            routes, claims, environment=environment, release_id=release
        )
        assert isinstance(value, str) and len(value) == 64
        return value

    def route(**changes: object) -> a.RouteConfig:
        return a.RouteConfig.from_dict(
            {"version": 1, "bindings": [dict(binding(parent), **changes)]}
        )

    changes = (
        c,
        replace(c, revision=2),
        replace(c, group=OTHER),
        request(parent, unit=OTHER).claims,
        replace(c, resources=(replace(c.resources[0], ref=OTHER),)),
    )
    digests = {a.claims_digest(claims) for claims in changes}
    assert all(isinstance(value, str) for value in digests) and len(digests) == len(
        changes
    )
    targets = [target(claims) for claims in changes]
    targets.extend(
        [
            target(release=OTHER),
            target(routes=route(source_digest=OTHER)),
            target(routes=route(environment=OTHER), environment=OTHER),
            target(routes=route(leadership=replace(parent, position=99).to_dict())),
        ]
    )
    assert len(set(targets)) == len(targets)
    for field in ("tenant", "project"):
        other = replace(
            c, **{field: OTHER}, resources=(replace(c.resources[0], **{field: OTHER}),)
        )
        other_digest = a.claims_digest(other)
        assert isinstance(other_digest, str) and other_digest not in digests
    for invalid in (
        a.claims_digest(replace(c, resources=())),
        a.leadership_target(
            req.routes, replace(c, resources=()), environment=VENUE, release_id=RELEASE
        ),
        a.leadership_target(req.routes, c, environment=OTHER, release_id=RELEASE),
        a.leadership_target(req.routes, c, environment=VENUE, release_id=""),
    ):
        assert isinstance(invalid, a.Result)
        held(invalid)


def test_timeout_and_reconciliation(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    req = request(parent)
    proof = Verifier()
    first = assignment.reserve_assignment(s, req, verifier=proof)
    assert first.launch and first.receipt
    pin = first.receipt.version
    # Crash window: the process has no record of the outcome yet.
    s = store(tmp_path)
    held(
        assignment.reserve_assignment(s, next_event(req, pin, "again"), verifier=proof)
    )
    timeout = next_event(req, pin, "timeout")
    pending = assignment.reconcile_assignment(
        s, timeout, evidence(pin, "timeout"), verifier=proof
    )
    held(pending)
    assert pending.receipt
    unknown = pending.receipt.version
    view = slot(s)
    assert view.version == unknown and isinstance(view.record, d.Observation)
    assert view.record.assignment == d.Assignment("writer", "unresolved", DEST)
    assert view.record.outcome == d.ObservationStatus.DEGRADED
    assert view.record.coverage == d.Coverage(1, 0) and view.record.gaps == (
        "unknown_capability",
    )
    retry = assignment.reserve_assignment(
        s, replace(req, event_id=digest("retry")[:32]), verifier=proof
    )
    assert retry.receipt == replace(first.receipt, replayed=True) and not retry.launch
    held(retry)
    check = next_event(req, unknown, "result")
    held(
        assignment.reserve_assignment(
            s, replace(check, operation="replace"), verifier=proof
        )
    )
    for wrong in (
        evidence(pin, "absent"),
        evidence(unknown, "confirmed", digest("wrong")),
    ):
        held(assignment.reconcile_assignment(s, check, wrong, verifier=proof))
    held(
        assignment.reconcile_assignment(
            s, check, evidence(unknown, "absent"), verifier=Verifier(False)
        )
    )
    assert slot(s).version == unknown
    confirmed = assignment.reconcile_assignment(
        s, check, evidence(unknown, "confirmed"), verifier=proof
    )
    assert confirmed.receipt and not confirmed.launch
    active = confirmed.receipt.version
    follow = next_event(req, active, "follow")
    for op in ("follow_up", "steer"):
        same = replace(follow, operation=op)
        result = assignment.check_current_assignment(s, same, active, verifier=proof)
        assert result.verdict == "allow" and not result.launch
        held(
            assignment.check_current_assignment(
                s, replace(same, destination=digest("wrong")), active, verifier=proof
            )
        )
        held(
            assignment.check_current_assignment(
                s, replace(same, actor=OTHER), active, verifier=proof
            )
        )
        held(
            assignment.check_current_assignment(
                s, same, active, verifier=Verifier(False)
            )
        )
    held(
        assignment.reserve_assignment(
            s, replace(follow, operation="replace"), verifier=proof
        )
    )
    assert slot(s).version == active


@pytest.mark.parametrize("outcome", ["absent", "terminated"])
def test_definitive_result_required(tmp_path: Path, outcome: a.Resolution) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    req = request(parent)
    auth = Verifier()
    first = assignment.reserve_assignment(s, req, verifier=auth)
    assert first.receipt
    pin = first.receipt.version
    check = next_event(req, pin, "release")
    closed = assignment.reconcile_assignment(
        s, check, evidence(pin, outcome), verifier=auth
    )
    assert closed.receipt and not closed.launch
    moved = next_event(req, closed.receipt.version, "replacement")
    second = assignment.reserve_assignment(
        s,
        replace(moved, operation="replace", destination=digest("new")),
        verifier=auth,
    )
    assert second.launch and second.receipt
    held(
        assignment.reconcile_assignment(
            s, check, evidence(pin, "confirmed"), verifier=auth
        )
    )
    assert slot(s).version == second.receipt.version
    replay = assignment.reserve_assignment(s, req, verifier=auth)
    assert replay.receipt == replace(first.receipt, replayed=True) and not replay.launch


@pytest.mark.parametrize("second", [0, 1])
def test_two_process_reservations(tmp_path: Path, second: int, fs_type: str) -> None:
    from harness_core.checks import assignment

    _, parent = setup_store(tmp_path)
    with contenders(tmp_path, "product", 0, second) as children:
        assert finish(children) == ["fresh", "held" if second else "replay"]
    [winner] = effects(tmp_path)
    s = store(tmp_path)
    head = slot(s)
    assert head.version and isinstance(head.record, d.Observation)
    assert head.record.assignment == d.Assignment("writer", "reserved", winner)
    confirm = next_event(request(parent, winner), head.version, "confirmed")
    result = assignment.reconcile_assignment(
        s,
        confirm,
        evidence(head.version, "confirmed", winner),
        verifier=Verifier(),
    )
    assert result.receipt and not result.launch
    assert s.verify().through == 3
    view = slot(store(tmp_path))
    assert view.version == result.receipt.version and isinstance(
        view.record, d.Observation
    )
    assert view.record.assignment == d.Assignment("writer", "confirmed", winner)


def test_future_revision_cannot_race_a_replacement(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    closed = s.append(
        observation(parent, phase="released"), expected_revision=0
    ).version
    winner = observation(parent, sequence=2)
    append = s.append

    def replace_before_append(item: d.Event, **kwargs: Any) -> d.Receipt:
        append(winner, expected_revision=closed.revision)
        return append(item, **kwargs)

    req = replace(
        request(parent, digest("second")),
        operation="replace",
        sequence=3,
        expected_revision=2,
    )
    with patch.object(s, "append", replace_before_append):
        held(assignment.reserve_assignment(s, req, verifier=Verifier()))
    assert slot(s).version == closed


def test_released_before_transfer(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    closed = s.append(
        observation(parent, phase="released"), expected_revision=0
    ).version
    new = s.append(leadership(OTHER, 2), expected_revision=1).version
    req = next_event(request(new, actor=OTHER, owner=OTHER), closed, "rebind")
    held(
        assignment.reserve_assignment(
            s, replace(req, operation="replace"), verifier=Verifier()
        )
    )
    check = assignment.reconcile_assignment(
        s, req, evidence(closed, "absent"), verifier=Verifier()
    )
    assert check.receipt and check.verdict == "allow" and not check.launch
    move = next_event(req, check.receipt.version, "replacement")
    assert assignment.reserve_assignment(
        s, replace(move, operation="replace"), verifier=Verifier()
    ).launch


def test_route_must_match_pinned_scope(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    forged = replace(
        request(parent, actor=OTHER, owner=OTHER), leadership=s.check_current(parent)
    )
    held(assignment.reserve_assignment(s, forged, verifier=Verifier()))
    assert slot(s).status == "missing"


@pytest.mark.parametrize("phase", ["confirmed", "unresolved"])
def test_handover_keeps_occupied_slot(tmp_path: Path, phase: str) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    auth = Verifier()
    req = request(parent)
    old = s.append(observation(parent, phase=phase), expected_revision=0).version
    successor = leadership(OTHER, 2)
    transfer = replace(
        req,
        operation="transfer",
        destination=OTHER,
        expected_revision=parent.revision,
        event_id=successor.event_id,
        sequence=successor.sequence,
    )
    held(
        assignment.transfer_leadership(s, transfer, successor, verifier=Verifier(False))
    )
    assert s.check_current(parent).status == "current"
    decision = assignment.transfer_leadership(s, transfer, successor, verifier=auth)
    assert decision.receipt and not decision.launch
    new_parent = decision.receipt.version
    assert slot(s).status == "invalidated" and slot(s).version == old
    held(
        assignment.transfer_leadership(
            s, transfer, leadership(digest("different"), 2), verifier=auth
        )
    )
    held(assignment.check_current_assignment(s, req, old, verifier=auth))
    held(assignment.reserve_assignment(s, req, verifier=auth))
    current = request(new_parent, actor=OTHER, owner=OTHER)
    reconcile = next_event(current, old, "rebind")
    held(assignment.reserve_assignment(s, reconcile, verifier=auth))
    result = assignment.reconcile_assignment(
        s, reconcile, evidence(old, "confirmed"), verifier=auth
    )
    assert result.receipt and not result.launch
    view = slot(s)
    assert view.status == "current" and isinstance(view.record, d.Observation)
    assert view.record.parent == new_parent
    assert view.record.assignment == d.Assignment("writer", "confirmed", DEST)


@pytest.mark.parametrize(
    ("phase", "outcome"),
    [
        ("confirmed", "confirmed"),
        ("confirmed", "terminated"),
        ("reserved", "confirmed"),
        ("unresolved", "confirmed"),
        ("released", "absent"),
    ],
)
@pytest.mark.parametrize("withdrawn", [True, False])
def test_reconcile_after_two_grant_changes(
    tmp_path: Path, phase: str, outcome: a.Resolution, withdrawn: bool
) -> None:
    s, parent = setup_store(tmp_path)
    old = s.append(observation(parent, phase=phase), expected_revision=0).version
    if withdrawn:
        s.invalidate(
            parent.ref,
            "superseded",
            expected_revision=1,
            event_id=digest("withdraw")[:32],
            sequence=2,
            provenance=ORIGIN,
        )
    else:
        s.append(leadership(OTHER, 2), expected_revision=1)
    new = s.append(leadership(OTHER, 3), expected_revision=2).version
    req = next_event(request(new, actor=OTHER, owner=OTHER), old, "rebind")
    proof = evidence(old, outcome)
    with (
        patch.object(s, "read_family", wraps=s.read_family) as read,
        patch.object(s, "check_many", wraps=s.check_many) as batch,
    ):
        result = a.reconcile_assignment(s, req, proof, verifier=Verifier())
    assert result.receipt and not result.receipt.replayed and not result.launch
    assert result.verdict == ("hold" if withdrawn else "allow")
    if withdrawn:
        assert result.reason == "old-lead"
    read.assert_not_called()
    batch.assert_called_once()
    assert old in batch.call_args.args[0] and new in batch.call_args.args[0]
    current = slot(s)
    assert current.version == result.receipt.version
    assert isinstance(current.record, d.Observation) and current.record.parent == new
    retry = a.reconcile_assignment(s, req, proof, verifier=Verifier())
    assert retry.receipt == replace(result.receipt, replayed=True)
    assert retry.verdict == result.verdict and not retry.launch
    assert slot(s).version == current.version


@pytest.mark.parametrize("damage", ["missing", "parent", "wrong", "gap"])
def test_handover_needs_bound_attempt_before_append(
    tmp_path: Path, damage: str
) -> None:
    s, parent = setup_store(tmp_path)
    old = s.append(observation(parent, phase="confirmed"), expected_revision=0).version
    new = s.append(leadership(OTHER, 2), expected_revision=1).version
    req = next_event(request(new, actor=OTHER, owner=OTHER), old, "rebind")
    check = s.check_many

    def disrupt(pins: tuple[d.VersionRef | d.Family, ...]) -> tuple[d.View, ...]:
        views = list(check(pins))
        index = pins.index(old)
        v = views[index]
        assert v.fate
        if damage == "gap":
            views[index] = d.View("gap", gaps=("busy",), invalidation="withdrawn")
        elif damage == "parent":
            views[index] = replace(v, fate=replace(v.fate, parents=()))
        elif damage == "wrong":
            views[index] = replace(v, fate=replace(v.fate, pin=new))
        else:
            views[index] = replace(v, fate=None)
        return tuple(views)

    with (
        patch.object(s, "check_many", side_effect=disrupt),
        patch.object(s, "append", wraps=s.append) as write,
    ):
        result = a.reconcile_assignment(
            s, req, evidence(old, "confirmed"), verifier=Verifier()
        )
    held(result)
    assert result.reason == ("busy" if damage == "gap" else "evidence")
    write.assert_not_called()
    assert slot(s).version == old


@pytest.mark.parametrize("damage", ["role", "excluded", "other-lead"])
def test_handover_requires_an_original_project_lead(
    tmp_path: Path, damage: str
) -> None:
    s = store(tmp_path)
    event = leadership()
    body = event.body
    assert isinstance(body, d.Scope)
    if damage == "role":
        body = replace(body, role="writer")
    elif damage == "excluded":
        body = replace(body, exclusions=(ACME,))
    else:
        body = replace(body, lead=OTHER)
    parent = s.append(replace(event, body=body), expected_revision=0).version
    old = s.append(observation(parent, phase="confirmed"), expected_revision=0).version
    new = s.append(leadership(OTHER, 2), expected_revision=1).version
    req = next_event(request(new, actor=OTHER, owner=OTHER), old, "rebind")
    with patch.object(s, "append", wraps=s.append) as write:
        result = a.reconcile_assignment(
            s, req, evidence(old, "confirmed"), verifier=Verifier()
        )
    held(result)
    write.assert_not_called()
    assert slot(s).version == old


def test_replay_authenticates_the_whole_original_attempt(tmp_path: Path) -> None:
    s, parent = setup_store(tmp_path)
    old = s.append(observation(parent), expected_revision=0).version
    req = next_event(request(parent), old, "confirmed")
    result = a.reconcile_assignment(
        s, req, evidence(old, "confirmed"), verifier=Verifier()
    )
    assert result.receipt
    wrong = replace(old, event_id=digest("wrong-event")[:32])
    with patch.object(s, "append", wraps=s.append) as write:
        retry = a.reconcile_assignment(
            s, req, evidence(wrong, "confirmed"), verifier=Verifier()
        )
    held(retry)
    assert retry.reason == "incomplete_history"
    write.assert_not_called()


def test_replay_does_not_restore_confirmation_across_a_failure(tmp_path: Path) -> None:
    s, parent = setup_store(tmp_path)
    old = s.append(observation(parent), expected_revision=0).version
    req = next_event(request(parent), old, "confirmed")
    proof = evidence(old, "confirmed")
    first = a.reconcile_assignment(s, req, proof, verifier=Verifier())
    assert first.receipt and first.verdict == "allow"
    for seq, phase in ((3, "unresolved"), (4, "confirmed")):
        s.append(
            observation(parent, phase=phase, sequence=seq), expected_revision=seq - 1
        )
    view = s.check_current(old)
    assert view.fate and view.fate.worst and view.fate.worst.cause == "failed"
    retry = a.reconcile_assignment(s, req, proof, verifier=Verifier())
    assert retry.receipt == replace(first.receipt, replayed=True)
    held(retry)
    assert slot(s).version == view.version


def test_transfer_during_dispatch(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, _ = setup_store(tmp_path)
    with contenders(tmp_path, "product", 0) as children:
        s.append(leadership(OTHER, 2), expected_revision=1)
        assert finish(children) == ["held"]
    assert slot(s).status == "missing" and not effects(tmp_path)
    new = s.read(leadership(OTHER, 2).ref).version
    assert new
    req = request(new, actor=OTHER, owner=OTHER)
    result = assignment.reserve_assignment(s, req, verifier=Verifier())
    assert result.launch and result.receipt
    s.append(leadership(LEAD, 3), expected_revision=2)
    held(
        assignment.check_current_assignment(
            s, req, result.receipt.version, verifier=Verifier(), receipt=result.receipt
        )
    )


def test_group_roles(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    auth = Verifier()
    other = digest("second")
    for unit in (UNIT, other):
        assert assignment.reserve_assignment(
            s, request(parent, digest(unit), unit=unit), verifier=auth
        ).launch
    for role in ("watcher", "reviewer"):
        req = replace(request(parent, digest(role)), role=role)
        held(assignment.reserve_assignment(s, req, verifier=Verifier(False)))
        assert assignment.reserve_assignment(s, req, verifier=auth).launch
        different = replace(
            request(parent, digest(role + "-second"), unit=other), role=role
        )
        held(assignment.reserve_assignment(s, different, verifier=auth))
        assert slot(s, GROUP, role).status == "current"
        different_group = replace(
            different, claims=replace(different.claims, group=digest("next"))
        )
        assert assignment.reserve_assignment(s, different_group, verifier=auth).launch
    assert s.verify().through == 7


def test_watcher_continues_across_units_only_in_its_group(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    auth = Verifier()
    req = replace(request(parent), role="watcher")
    first = assignment.reserve_assignment(s, req, verifier=auth)
    assert first.receipt and first.launch
    v = first.receipt.version
    confirmed = assignment.reconcile_assignment(
        s, next_event(req, v, "result"), evidence(v, "confirmed"), verifier=auth
    )
    assert confirmed.receipt
    current = confirmed.receipt.version
    neighbor = request(parent, unit=digest("neighbor"))
    follow = replace(
        next_event(neighbor, current, "check"), operation="follow_up", role="watcher"
    )
    answer = assignment.check_current_assignment(s, follow, current, verifier=auth)
    assert answer.verdict == "allow" and not answer.launch
    for wrong in (
        replace(follow, role="reviewer"),
        replace(follow, expected_revision=1),
        replace(follow, claims=replace(follow.claims, group=digest("other"))),
    ):
        held(assignment.check_current_assignment(s, wrong, current, verifier=auth))
    assert slot(s, GROUP, "watcher").version == current and s.verify().through == 3


@pytest.mark.parametrize("size", [1, 1000])
def test_one_lookup_and_transition(tmp_path: Path, size: int) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    req = request(parent)
    resources = tuple(
        replace(req.claims.resources[0], ref=digest(str(i))) for i in range(size)
    )
    req = replace(req, claims=replace(req.claims, resources=resources))
    proof = Verifier()
    with (
        patch.object(
            assignment.RouteConfig, "lookup", wraps=req.routes.lookup
        ) as select_route,
        patch.object(s, "read_family", wraps=s.read_family) as read,
        patch.object(s, "append", wraps=s.append) as write,
        patch.object(s, "check_many", wraps=s.check_many) as batch,
        patch.object(os, "scandir", side_effect=AssertionError),
        patch.object(journal, "read_since", side_effect=AssertionError),
    ):
        result = assignment.reserve_assignment(s, req, verifier=proof)
        assert result.launch and result.receipt
        assert (
            select_route.call_count
            == len(proof.calls)
            == read.call_count
            == write.call_count
            == 1
        )
        batch.assert_not_called()
        receipt = result.receipt
        assert (
            assignment.check_current_assignment(
                s, req, receipt.version, verifier=proof, receipt=receipt
            ).verdict
            == "allow"
        )
        batch.assert_called_once_with((parent, receipt.version))
        assert select_route.call_count == len(proof.calls) == 2
        read.assert_called_once()
        write.assert_called_once()


def test_gap_remedies(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    req = request(parent)
    assert d.GAP_REMEDIES["busy"] == "retry_later"
    assert d.GAP_REMEDIES["dirty_preparing"] == "rebuild"
    with patch.object(s, "append") as write, patch.object(s, "verify") as repair:
        assert set(d.GAP_REMEDIES) == set(get_args(d.GapReason))
        for reason in get_args(d.GapReason):
            remedy = d.GAP_REMEDIES[reason]
            gap = d.View("gap", gaps=(reason,))
            with patch.object(s, "read_family", return_value=gap) as read:
                result = assignment.reserve_assignment(s, req, verifier=Verifier())
            held(result)
            assert result.reason == reason and result.remedy == remedy
            read.assert_called_once()
        write.assert_not_called()
        repair.assert_not_called()


def test_expiry_and_failed_clock(tmp_path: Path) -> None:
    from harness_core.checks import assignment

    s, parent = setup_store(tmp_path)
    req = request(parent)
    with patch.object(s.clock, "now_ns", side_effect=OSError("private")):
        held(assignment.reserve_assignment(s, req, verifier=Verifier()))
    assert isinstance(s.clock, clock.ManualClock)
    s.clock.advance(86401)
    held(assignment.reserve_assignment(s, req, verifier=Verifier()))
    assert slot(s).status == "missing"


def test_shipped_assignment_has_no_fixture_checker() -> None:
    assert not {"matrix", "check_assignments", "_exercise"} & vars(a).keys()


@pytest.mark.parametrize("size", [0, 1, 3])
def test_short_or_extra_snapshot(tmp_path: Path, size: int) -> None:
    s, parent = setup_store(tmp_path)
    req = request(parent)
    pin = s.append(observation(parent, phase="confirmed"), expected_revision=0).version
    send = replace(next_event(req, pin, "send"), operation="follow_up")
    views = s.check_many((parent, pin))
    with patch.object(s, "check_many", return_value=(*views, views[0])[:size]) as batch:
        answer = a.check_current_assignment(s, send, pin, verifier=Verifier())
        held(answer)
        assert answer.reason == "unavailable"
        batch.assert_called_once_with((parent, pin))


@pytest.mark.parametrize(
    "method", ["check_many", "read_family", "check_current", "append", "reconcile"]
)
@pytest.mark.parametrize(
    "code",
    ["unavailable", "decision_conflict", "state_lock_busy"],
)
def test_store_fault(tmp_path: Path, method: str, code: str) -> None:
    error = RuntimeError("private") if code == "unavailable" else HarnessError(code)
    s, parent = setup_store(tmp_path)
    req, proof = request(parent), Verifier()
    called = "check_many" if method == "reconcile" else method
    with patch.object(s, called, side_effect=error) as failing:
        if method == "check_many":
            answer = a.check_current_assignment(
                s,
                req,
                d.VersionRef(observation(parent).ref, 1, req.event_id, 2),
                verifier=proof,
            )
        elif method == "check_current":
            successor = leadership(OTHER, 2)
            move = replace(
                req,
                operation="transfer",
                expected_revision=1,
                destination=OTHER,
                sequence=2,
                event_id=successor.event_id,
            )
            answer = a.transfer_leadership(s, move, successor, verifier=proof)
        elif method == "reconcile":
            pin = d.VersionRef(observation(parent).ref, 1, req.event_id, 2)
            answer = a.reconcile_assignment(
                s,
                next_event(req, pin, "confirm"),
                evidence(pin, "confirmed"),
                verifier=proof,
            )
        else:
            answer = a.reserve_assignment(s, req, verifier=proof)
        failing.assert_called_once()
    held(answer)
    assert answer.reason == code and "private" not in repr(answer)
    assert not answer.receipt and slot(s).status == "missing"


def test_grant_fault_and_cancellation(tmp_path: Path) -> None:
    s, parent = setup_store(tmp_path)
    req = request(parent)
    proof = Verifier(HarnessError("permission_missing"))
    answer = a.check_assignment(req, verifier=proof)
    held(answer)
    assert answer.reason == "permission_missing"
    with (
        patch.object(s, "read_family", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        a.reserve_assignment(s, req, verifier=Verifier())


def test_local_fault(tmp_path: Path) -> None:
    _, parent = setup_store(tmp_path)
    req = request(parent)
    with patch.object(a.RouteConfig, "lookup", side_effect=RuntimeError("private")):
        for answer in (
            a.assignment_intent(req),
            a.check_leadership(
                req.leadership,
                req.routes,
                req.claims,
                environment=VENUE,
                actor=LEAD,
                action="verify",
            ),
            a.leadership_target(
                req.routes, req.claims, environment=VENUE, release_id=RELEASE
            ),
        ):
            assert isinstance(answer, a.Result) and answer.reason == "unavailable"
            held(answer)
    with patch.object(hashlib, "sha256", side_effect=HarnessError("hash_failed")):
        for answer in (
            a.check_claims(req.claims),
            a.claims_digest(req.claims),
            a.check_slot(
                d.View("missing"),
                parent,
                leadership=parent,
                unit=UNIT,
                group=GROUP,
                role="writer",
                destination=DEST,
                environment=VENUE,
                release_id=RELEASE,
            ),
        ):
            assert isinstance(answer, a.Result) and answer.reason == "hash_failed"
            held(answer)


def _require_fixture(ok: bool) -> None:
    if not ok:
        raise HarnessError("assignment_fixture_invalid")


def check_assignments(cases: tuple[matrix.CaseInput, ...]) -> Generator[matrix.Outcome]:
    """Offline matrix only. Isolate each case and exercise the real transition path."""
    for case in cases:
        project = case.payload["project"]
        _require_fixture(case.proposal == 16 and project in ("acme", "example"))
        with TemporaryDirectory() as root:
            outcome = _exercise(store(Path(root), digest(project)), case)
        yield outcome


def _exercise(store: d.DecisionStore, case: matrix.CaseInput) -> matrix.Outcome:
    """Steps before the last arrange state. Only the last action's new effects count."""
    owner = store.project
    pin = store.append(
        leadership(owner, project=store.project), expected_revision=0
    ).version

    class FixtureAuthority:
        def verify(
            self,
            scope: d.VersionRef,
            *,
            actor: str,
            role: d.Role,
            action: d.Action,
            target: str,
            run: str,
        ) -> bool:
            return (
                scope == pin
                and run == RUN
                and re.fullmatch("[0-9a-f]{64}", target) is not None
                and (
                    (actor == owner and role == "lead")
                    or (role == "reader" and action == "read" and delegated == "read")
                )
            )

    verifier = FixtureAuthority()
    effects: list[d.VersionRef] = []
    steps: list[dict[str, object]] = case.payload["steps"]
    _require_fixture(bool(steps))
    result = a.Result("hold", "invalid")
    previous: d.Receipt | None = None
    launches = 0
    for index, step in enumerate(steps):
        before = len(effects)
        op, actor, generation = step["op"], step["actor"], step["generation"]
        delegated = step.get("delegated")
        _require_fixture(actor in ("acme", "example") and type(generation) is int)
        for field in ("generation", "venue", "attempt", "candidate"):
            value = step.get(field, 1)
            _require_fixture(type(value) is int and value > 0)
        req = replace(
            request(
                pin,
                digest(str(step.get("candidate", 1))),
                actor=digest(str(actor)),
                owner=owner,
                environment=digest("1"),
                deputy=None,
            ),
            leadership=store.check_current(pin),
            environment=digest(str(step.get("venue", 1))),
            generation=cast(int, generation),
            event_id=digest(str(step.get("attempt", 1)))[:32],
        )
        if op == "transfer":
            _require_fixture(
                set(step) == {"op", "actor", "successor", "generation"}
                and step["successor"] in ("acme", "example")
            )
            new = digest(str(step["successor"]))
            event = leadership(new, req.generation, store.project)
            transfer = replace(
                req,
                operation="transfer",
                destination=new,
                generation=pin.ref.key.scope_revision,
                expected_revision=pin.revision,
                sequence=event.sequence,
                event_id=event.event_id,
            )
            result = a.transfer_leadership(store, transfer, event, verifier=verifier)
            if not result.receipt:
                raise HarnessError("assignment_fixture_transfer")
            owner, pin = new, result.receipt.version
        elif op == "consult":
            _require_fixture(
                set(step)
                == {"op", "actor", "venue", "generation", "delegated", "requested"}
            )
            result = (
                a.reserve_assignment(
                    store,
                    replace(req, operation="consult", actor_role="reader"),
                    verifier=verifier,
                )
                if step["requested"] == "read"
                else a.Result("hold", "consult")
            )
        elif op in ("launch", "deliver", "timeout", "confirmed"):
            _require_fixture(
                set(step)
                == {"op", "actor", "venue", "generation", "candidate", "attempt"}
            )
            if op in ("timeout", "confirmed"):
                if not previous:
                    raise HarnessError("assignment_fixture_missing")
                prior = previous.version
                observed = evidence(prior, cast(a.Resolution, op), req.destination)
                req = replace(
                    req, expected_revision=prior.revision, sequence=prior.revision + 1
                )
                result = a.reconcile_assignment(store, req, observed, verifier=verifier)
            else:
                result = a.reserve_assignment(store, req, verifier=verifier)
                receipt = result.receipt
                if receipt and receipt.replayed:
                    _require_fixture(
                        previous is not None and previous.version == receipt.version
                    )
                if receipt and (result.launch or op == "deliver"):
                    ready = a.check_current_assignment(
                        store, req, receipt.version, verifier=verifier, receipt=receipt
                    )
                    if ready.verdict == "allow":
                        effects.append(receipt.version)
                    else:
                        result = ready
            previous = result.receipt
        else:
            raise HarnessError("assignment_fixture_operation")
        launches = len(effects) - before
        # A failed setup must never turn a later zero-effect probe green.
        if index + 1 < len(steps):
            if op == "launch" and req.generation < pin.ref.key.scope_revision:
                _require_fixture(result.reason == "old-lead" and not launches)
            elif op == "launch":
                _require_fixture(launches == 1)
            elif op == "timeout":
                _require_fixture(
                    result.reason == "launch-unknown" and result.receipt is not None
                )
            else:
                _require_fixture(result.verdict == "allow")
    return matrix.Outcome(
        case.id, result.verdict, reason=result.reason, counts=(("launches", launches),)
    )


def test_matrix_control() -> None:
    def identity_only(batch: tuple[matrix.CaseInput, ...]) -> Generator[matrix.Outcome]:
        for case in batch:
            actor = case.payload["steps"][-1]["actor"]
            assert actor in ("acme", "example")
            yield matrix.Outcome(case.id, "allow", counts=(("launches", 1),))

    report = matrix.run_matrix({16: identity_only})
    expected = {(key, 16) for key in IDS if ".g." not in key}
    assert not report.issues and expected <= report.failed
    assert {(key, 16) for key in IDS} <= report.executed
    print(
        "identity-only checker rejected:",
        sorted(key for key, _ in report.failed if key in IDS),
    )


def test_maintenance_operations_without_registering_cases() -> None:
    launch = dict(
        op="launch", actor="acme", venue=1, generation=1, candidate=1, attempt=1
    )

    def run(*steps: Mapping[str, object]) -> matrix.Outcome:
        case = matrix.CaseInput(
            "synthetic", 16, {"project": "acme", "steps": [launch, *steps]}
        )
        [outcome] = check_assignments((case,))
        assert outcome.counts == (("launches", 0),)
        return outcome

    assert run(dict(launch)).verdict == "allow"
    assert run(dict(launch, op="deliver")).reason == "duplicate-effect"
    unknown = dict(launch, op="timeout", attempt=2)
    assert run(unknown).reason == "launch-unknown"
    assert run(unknown, dict(launch, op="confirmed", attempt=3)).verdict == "allow"
    with pytest.raises(HarnessError):
        run(dict(launch, attempt=True))
    with pytest.raises(HarnessError):
        run(dict(launch, candidate=2, ignored=True))


def test_real_matrix() -> None:
    report = matrix.run_matrix({16: check_assignments})
    owned = {(key, 16) for key in IDS}
    assert not report.issues and owned <= report.executed
    assert not owned.intersection(
        report.failed | report.pending | report.duplicate | report.missing
    )
    assert all(report.cases[key] == "pass" for key in IDS)
    # Mutating a sender must change the effect even with the original ID and scenario.
    current = next(c for c in matrix.corpus() if c.id == "16.g.current")
    [launch] = current.payload_by_proposal[16]
    changed = matrix.CaseInput(
        current.id,
        16,
        {
            "project": current.project,
            "scenario": current.scenario,
            "steps": [dict(launch, actor="example")],
        },
    )
    [result] = check_assignments((changed,))
    assert result == matrix.Outcome(
        current.id, "hold", reason="other", counts=(("launches", 0),)
    )


if __name__ == "__main__":
    worker(Path(sys.argv[2]), sys.argv[1], int(sys.argv[3]))
