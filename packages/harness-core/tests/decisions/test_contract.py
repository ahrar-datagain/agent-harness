"""The public contract. Never inspect a journal or SQL table here."""

import datetime as dt
from dataclasses import replace
from pathlib import Path

import pytest

from harness_core import clock, leak, paths
from harness_core import decisions as d
from harness_core.decisions import DecisionStore as Store
from harness_core.decisions.contract import Precondition
from harness_core.errors import HarnessError

from .test_store import (
    ACME,
    DAY,
    ORIGIN,
    SCOPE,
    TENANT,
    checkpoint,
    claim,
    event,
    observation,
)


@pytest.fixture
def stream(tmp_path: Path) -> Store:
    return Store(
        paths.resolve({"HOME": str(tmp_path)}),
        TENANT,
        ACME,
        denylist=leak.Denylist.parse(""),
        clock=clock.ManualClock(0),
        tz=dt.UTC,
    )


def test_ordered_compares_and_delivery(stream: Store) -> None:
    a, b = event("a"), event("b")
    assert stream.read(a.ref).status == "missing" and not stream.root.exists()
    conditions = ((a.ref.family, 0), (b.ref.family, 0))
    first = stream.append(a, expected_revision=0, preconditions=conditions)
    other = stream.append(b, expected_revision=0)
    retry = replace(a, event_id="e" * 32)
    assert stream.append(
        retry, expected_revision=0, preconditions=conditions
    ) == replace(first, replayed=True)
    with pytest.raises(HarnessError, match="decision_conflict"):
        stream.append(retry, expected_revision=0, preconditions=conditions[::-1])
    with pytest.raises(HarnessError, match="decision_conflict"):
        stream.append(
            replace(a, body=replace(SCOPE, expires=clock.utc_stamp(DAY))),
            expected_revision=0,
            preconditions=conditions,
        )
    with pytest.raises(HarnessError, match="decision_event_reused"):
        stream.append(
            replace(a, event_id=other.version.event_id),
            expected_revision=0,
            preconditions=conditions,
        )
    # A transport id on a historical reply is never bound.
    c = replace(event("c"), event_id=retry.event_id)
    with pytest.raises(HarnessError, match="decision_conflict"):
        stream.append(c, expected_revision=0, preconditions=conditions)
    assert stream.append(c, expected_revision=0).version.position == 3


def test_pins_and_withdrawals(stream: Store) -> None:
    root = stream.append(event(), expected_revision=0)
    v = root.version
    one = stream.append(event("first", body=checkpoint(v)), expected_revision=0).version
    two = stream.append(
        event("second", body=observation(v)), expected_revision=0
    ).version
    last = stream.append(
        event("both", body=claim(one, two)), expected_revision=0
    ).version
    batch = (last, v, two, last, one)
    assert tuple(r.version for r in stream.check_many(batch)) == batch
    assert all(r.status == "current" for r in stream.check_many(batch))
    gone = stream.invalidate(
        v.ref,
        "revoked",
        expected_revision=1,
        event_id="d" * 32,
        sequence=2,
        provenance=ORIGIN,
    )
    assert stream.append(event(), expected_revision=0) == replace(root, replayed=True)
    assert stream.check_current(v).version == gone.version
    assert stream.check_current(v).invalidation == "revoked"
    with pytest.raises(HarnessError, match="decision_conflict"):
        stream.append(event(sequence=3), expected_revision=2)
    fresh = stream.append(event(sequence=3, generation=2), expected_revision=2)
    assert stream.check_current(fresh.version).status == "current"
    assert stream.check_current(v).invalidation == "superseded"
    assert stream.check_current(last).invalidation == "stale_dependency"
    with pytest.raises(HarnessError, match="decision_conflict"):
        stream.append(
            event("after"), expected_revision=0, preconditions=((one.ref.family, 1),)
        )
    with pytest.raises(HarnessError):
        stream.append(
            event("bad", body=claim(replace(fresh.version, position=1))),
            expected_revision=0,
        )


def test_one_transition_rule(stream: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core.decisions import contract

    seen: list[tuple[int, int]] = []
    original = contract.compare_revision

    def observe(expected: int, current: int) -> None:
        seen.append((expected, current))
        original(expected, current)

    monkeypatch.setattr(contract, "compare_revision", observe)
    a = event()
    v = stream.append(a, expected_revision=0).version
    with pytest.raises(HarnessError, match="decision_conflict"):
        stream.append(
            event("next"), expected_revision=0, preconditions=((v.ref.family, 0),)
        )
    assert (0, 0) in seen and (0, 1) in seen


def test_unchanged_counter_survives_renewal(stream: Store) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    root = stream.append(event(), expected_revision=0).version
    count = stream.append(
        event("counter", body=claim(root)), expected_revision=0
    ).version
    current = stream.append(
        event(sequence=2, generation=2), expected_revision=1
    ).version
    assert stream.check_current(count).invalidation == "stale_dependency"
    family = count.ref.family
    strict = ((family, 1),)
    same: tuple[Precondition, ...] = ((family, 1, "unchanged"),)
    settled = event("settle", body=claim(current))
    with pytest.raises(HarnessError, match="decision_conflict"):
        stream.append(settled, expected_revision=0, preconditions=strict)
    first = stream.append(settled, expected_revision=0, preconditions=same)
    assert (
        not first.replayed and stream.check_current(first.version).status == "current"
    )
    with pytest.raises(HarnessError, match="decision_conflict"):
        stream.append(settled, expected_revision=0, preconditions=strict)
    ready = Barrier(2, timeout=10)

    def advance(sequence: int) -> str:
        change = event("counter", body=claim(current), sequence=sequence)
        ready.wait()
        try:
            stream.append(change, expected_revision=1, preconditions=same)
            return "published"
        except HarnessError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(advance, (2, 3))) == ["decision_conflict", "published"]
    with pytest.raises(HarnessError, match="decision_conflict"):
        stream.append(event("late"), expected_revision=0, preconditions=same)
    assert stream.append(settled, expected_revision=0, preconditions=same).replayed
    assert (
        stream.append(
            event("next"), expected_revision=0, preconditions=((family, 2),)
        ).version.position
        == 6
    )
    checked = stream.verify(page_bytes=1)
    assert not checked.problems and checked.through == 6


def test_family_and_version_share_one_snapshot(stream: Store) -> None:
    a, b = event("known"), event("unknown")
    first = stream.append(a, expected_revision=0).version
    requested = (b.ref.family, first, a.ref.family, b.ref.family)
    missing, exact, head, again = stream.check_many(requested)
    assert missing == again == d.View("missing")
    assert exact == head and exact.version == first
    second = stream.append(b, expected_revision=0).version
    assert stream.check_many(requested)[0].version == second
    with pytest.raises(HarnessError, match="decision_conflict"):
        stream.append(
            event("later"), expected_revision=0, preconditions=((b.ref.family, 0),)
        )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("withdraw", [False, True])
def test_dependency_change_precedes_expiry(
    stream: Store, reverse: bool, withdraw: bool
) -> None:
    grant = stream.append(event(), expected_revision=0).version
    original = event("reading", body=observation(grant))
    reading = stream.append(original, expected_revision=0).version
    pins = (grant, reading) if reverse else (reading, grant)
    proof = stream.append(
        event("proof", body=claim(*pins)), expected_revision=0
    ).version
    dependent = stream.append(
        event("nested", body=claim(proof)), expected_revision=0
    ).version
    if withdraw:
        stream.invalidate(
            reading.ref,
            "failed_producer",
            expected_revision=1,
            event_id="e" * 32,
            sequence=2,
            provenance=ORIGIN,
        )
    else:
        stream.append(
            event("reading", body=observation(grant), sequence=2), expected_revision=1
        )
    assert isinstance(stream.clock, clock.ManualClock)
    stream.clock.set(clock.parse_utc_stamp(SCOPE.expires))
    direct, nested, expired = stream.check_many((proof, dependent, grant))
    assert direct.invalidation == nested.invalidation == "stale_dependency"
    assert expired.invalidation == "expired"
    assert stream.read(proof.ref) == direct
    assert stream.check_current(dependent) == nested
