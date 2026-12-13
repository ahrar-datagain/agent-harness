"""Compare bounded pin inspection with an independent chronological fold."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from harness_core import decisions as d
from harness_core.decisions import database, model
from harness_core.errors import HarnessError

from .test_store import (
    ORIGIN,
    SCOPE,
    checkpoint,
    claim,
    digest,
    event,
    observation,
    revoke,
    store,
)


def test_reissue_never_restores_the_original_grant(tmp_path: Path) -> None:
    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    original = db.append(
        event("source", body=observation(root)), expected_revision=0
    ).version
    carried = db.append(
        event("proof", body=claim(original)), expected_revision=0
    ).version
    gone = revoke(db, root).version
    new = db.append(event(sequence=3, generation=2), expected_revision=2).version
    old, proof, live, source = db.check_many((root, carried, new, original))
    assert old.invalidation == "withdrawn" and old.version == new
    assert old.fate and old.fate.pin == root and old.fate.original == event()
    assert old.fate.first == old.fate.worst == d.PinChange(gone, "withdrawn", "revoked")
    assert live.status == "current" and live.fate and live.fate.worst is None
    assert source.invalidation == proof.invalidation == "stale_dependency"
    assert source.fate and source.fate.parents == (old.fate,)
    assert proof.fate and proof.fate.parents == (source.fate,)
    assert proof.fate.dependency == source.fate.dependency == old.fate.worst


def test_failure_between_good_readings_stays_visible(tmp_path: Path) -> None:
    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    body = observation(root)
    first = db.append(event("reading", body=body), expected_revision=0).version
    bad = replace(body, outcome=d.ObservationStatus.FAILED, gaps=("failed",))
    second = db.append(
        event("reading", body=bad, sequence=2), expected_revision=1
    ).version
    current = db.append(
        event("reading", body=body, sequence=3), expected_revision=2
    ).version
    a, b, c = db.check_many((first, second, current))
    assert a.invalidation == "failed"
    assert a.fate and a.fate.first == a.fate.worst == d.PinChange(second, "failed")
    assert b.fate and b.fate.original.body == bad
    assert b.fate.worst == d.PinChange(current, "replaced")
    assert c.status == "current"


def test_missing_index_is_refused_without_repair(tmp_path: Path) -> None:
    db = store(tmp_path)
    v = db.append(event(), expected_revision=0).version
    with closing(sqlite3.connect(db.root / "history", autocommit=True)) as raw:
        raw.execute("DROP INDEX IF EXISTS pin_changes")
    assert db.check_current(v).gaps == ("missing_history_index",)
    with pytest.raises(HarnessError, match="missing_history_index"):
        db.append(event("other"), expected_revision=0)
    assert db.verify().problems[0].reason == "missing_history_index"
    with closing(sqlite3.connect(db.root / "history")) as raw:
        assert not raw.execute("PRAGMA index_info(pin_changes)").fetchall()


@pytest.mark.parametrize("reason", ["revoked", "expired", "superseded"])
def test_first_change_is_not_always_the_worst(tmp_path: Path, reason: str) -> None:
    db = store(tmp_path)
    v = db.append(event(), expected_revision=0).version
    second = db.append(event(generation=2, sequence=2), expected_revision=1).version
    clean = db.check_current(v)
    assert clean.fate and clean.fate.scope_ended
    assert clean.fate.first == clean.fate.worst == d.PinChange(second, "replaced")
    gone = db.invalidate(
        second.ref,
        reason,
        expected_revision=2,
        event_id=digest(reason)[:32],
        sequence=3,
        provenance=ORIGIN,
    ).version
    direct = db.check_current(second)
    assert direct.fate and not direct.fate.scope_ended
    new = db.append(event(generation=3, sequence=4), expected_revision=3).version
    old, prior, live = db.check_many((v, second, new))
    assert old.fate and prior.fate and not old.fate.scope_ended
    assert old.fate.first == clean.fate.first
    assert old.fate.worst == prior.fate.first == d.PinChange(gone, "withdrawn", reason)
    assert old.invalidation == prior.invalidation == "withdrawn"
    assert live.status == "current" and live.fate and not live.fate.scope_ended


def test_history_matches_independent_ordered_fold(tmp_path: Path) -> None:
    db = store(tmp_path)
    grant = db.append(event(), expected_revision=0).version
    body = observation(grant)
    signals = (
        "ok",
        "ok",
        "failed",
        "ok",
        "withdraw",
        "ok",
        "degraded",
        "unmeasured",
        "ok",
        "withdraw",
        "ok",
        "ok",
    )
    pins: list[d.VersionRef] = []
    events: list[d.Event] = []
    for number, item in enumerate(signals, 1):
        next_read = body
        if item == "failed":
            next_read = replace(
                body, outcome=d.ObservationStatus.FAILED, gaps=("failed",)
            )
        if item == "degraded":
            next_read = replace(
                body, outcome=d.ObservationStatus.DEGRADED, gaps=("degraded",)
            )
        if item == "unmeasured":
            next_read = replace(
                body,
                outcome=d.ObservationStatus.UNMEASURED,
                gaps=("unmeasured",),
                coverage=d.Coverage(1, 0),
            )
        candidate = event("reading", body=next_read, sequence=number, generation=number)
        if item == "withdraw":
            candidate = replace(
                candidate, ref=pins[-1].ref, body=model.Withdrawal("intervening_change")
            )
        events.append(candidate)
        pins.append(db.append(candidate, expected_revision=number - 1).version)
        db.append(event(f"other-{number}"), expected_revision=0)
    # Deliberately walk the whole suffix for each pin, with no production
    # classifier, index, recursive walk or rank comparator.
    order = (*reversed(range(len(pins))), 0, 3, 0)
    views = db.check_many(tuple(pins[i] for i in order))
    for i, view in zip(order, views, strict=True):
        fate = view.fate
        assert fate and fate.pin == pins[i] and fate.original == events[i]
        assert view.version == pins[-1]
        first = worst = None
        for j in range(i + 1, len(pins)):
            value = signals[j]
            if value == "withdraw":
                change = d.PinChange(pins[j], "withdrawn", "intervening_change")
                worst = change
            elif value != "ok":
                change = d.PinChange(pins[j], "failed")
                if not worst or worst.cause != "withdrawn":
                    worst = change
            else:
                change = d.PinChange(pins[j], "replaced")
                worst = worst or change
            first = first or change
        assert fate.first == first and fate.worst == worst
        assert (fate.interruption is not None) == any(v != "ok" for v in signals[i:])
    assert not db.verify(page_bytes=1).problems


def test_diamond_uses_original_parents_after_rebind(tmp_path: Path) -> None:
    db = store(tmp_path)
    grant = db.append(event(), expected_revision=0).version
    left = db.append(
        event("left", body=observation(grant)), expected_revision=0
    ).version
    right = db.append(
        event("right", body=observation(grant)), expected_revision=0
    ).version
    proof = db.append(
        event("proof", body=claim(left, right)), expected_revision=0
    ).version
    gone = revoke(db, grant).version
    fresh = db.append(event(generation=2, sequence=3), expected_revision=2).version
    updated = db.append(
        event("proof", body=claim(fresh), sequence=2, generation=2), expected_revision=1
    ).version
    old, live = db.check_many((proof, updated))
    assert old.fate and old.fate.worst == d.PinChange(updated, "replaced")
    assert old.fate.dependency == d.PinChange(gone, "withdrawn", "revoked")
    a, b = old.fate.parents
    assert a.pin == left and b.pin == right
    assert a.parents[0] is b.parents[0]
    assert live.status == "current" and live.fate and not live.fate.interruption


@pytest.mark.parametrize(
    "damage", ["first", "missing", "middle", "edge", "original", "head"]
)
def test_cannot_infer_clean_replacement_with_incomplete_proof(
    tmp_path: Path, damage: str
) -> None:
    db = store(tmp_path)
    grant = db.append(event(), expected_revision=0).version
    # Give the selected middle witness its own class, independently of
    # what an outside edit later does to the body bytes.
    reading = observation(grant)
    pins: list[d.VersionRef] = []
    for i in range(1, 7):
        sample = (
            replace(reading, outcome=d.ObservationStatus.FAILED, gaps=("failed",))
            if damage == "middle" and i == 4
            else reading
        )
        pins.append(
            db.append(
                event("reading", body=sample, sequence=i), expected_revision=i - 1
            ).version
        )
    original = pins[0]
    assert db.check_current(original).invalidation == (
        "failed" if damage == "middle" else "superseded"
    )
    with database.connection(db.root / "history", write=True) as conn:
        if damage == "edge":
            conn.execute("DELETE FROM edge WHERE child=?", (pins[1].position,))
        elif damage == "missing":
            conn.execute("DELETE FROM ev WHERE p=?", (pins[1].position,))
        else:
            i = {"original": 0, "first": 1, "middle": 3, "head": -1}[damage]
            conn.execute("UPDATE ev SET body=x'FF' WHERE p=?", (pins[i].position,))
    old, healthy = db.check_many((original, grant))
    assert old.gaps == ("incomplete_history",) and old.fate is None
    assert healthy.status == "current"
    assert db.verify().problems


def test_exact_identity_and_no_reverse_invalidation(tmp_path: Path) -> None:
    db = store(tmp_path)
    grant = db.append(event(), expected_revision=0).version
    child = db.append(
        event("source", body=observation(grant)), expected_revision=0
    ).version
    db.invalidate(
        child.ref,
        "failed_producer",
        expected_revision=1,
        event_id=digest("gone")[:32],
        sequence=2,
        provenance=ORIGIN,
    )
    for pin in (
        replace(grant, position=child.position),
        replace(grant, event_id=child.event_id),
        replace(
            grant,
            ref=replace(
                grant.ref, key=replace(grant.ref.key, input_digest=digest("wrong"))
            ),
        ),
        replace(grant, revision=9),
    ):
        wrong, good = db.check_many((pin, grant))
        assert wrong.gaps and not wrong.fate
        assert (
            good.status == "current"
            and good.fate
            and not good.fate.worst
            and not good.fate.interruption
        )
    assert db.read(grant.ref).fate is None
    assert db.check_many((grant.ref.family,))[0].fate is None


def test_signal_partition_and_index_agree_on_every_state(tmp_path: Path) -> None:
    from typing import get_args, get_type_hints

    from harness_core.decisions import contract

    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    rows: list[tuple[d.Event, d.PinCause]] = [(event(), "replaced")]
    outcomes: dict[d.ObservationStatus, d.PinCause] = {
        d.ObservationStatus.OK: "replaced",
        d.ObservationStatus.FAILED: "failed",
        d.ObservationStatus.DEGRADED: "failed",
        d.ObservationStatus.UNMEASURED: "failed",
    }
    assert set(outcomes) == set(d.ObservationStatus)
    base = observation(root)
    for result, why in outcomes.items():
        obs = (
            base
            if result == d.ObservationStatus.OK
            else replace(
                base, outcome=result, coverage=d.Coverage(1, 0), gaps=("failed",)
            )
        )
        rows.append((event(f"outcome-{result}", body=obs), why))
    phases: dict[str, d.PinCause] = {
        "reserved": "failed",
        "unresolved": "failed",
        "released": "withdrawn",
        "confirmed": "replaced",
    }
    assert set(phases) == set(get_args(get_type_hints(d.Assignment)["phase"]))
    for phase, why in phases.items():
        slot = d.Assignment.from_dict(
            {"role": "writer", "phase": phase, "destination": digest("one")}
        )
        obs = replace(
            base,
            subject="assignment",
            assignment=slot,
            outcome=d.ObservationStatus.DEGRADED
            if phase == "unresolved"
            else d.ObservationStatus.OK,
            gaps=("unknown_capability",) if phase == "unresolved" else (),
        )
        template = event(f"phase-{phase}", body=base)
        ref = replace(template.ref, key=replace(template.ref.key, action="assign"))
        rows.append((replace(template, ref=ref, body=obs), why))
    states: dict[str, d.PinCause] = {
        "withdrawn": "withdrawn",
        "refuted": "failed",
        "unproven": "failed",
        "gap": "failed",
        "supported": "replaced",
    }
    assert set(states) == set(get_args(get_type_hints(d.Claim)["status"]))
    for state, why in states.items():
        data = claim(root).to_dict()
        data.update(status=state, next_owner=digest("next"))
        rows.append((event(f"claim-{state}", body=d.Claim.from_dict(data)), why))
    actions: dict[str, d.PinCause] = {
        "proceed": "replaced",
        "hold": "failed",
        "revise": "failed",
        "investigate": "failed",
        "withdraw": "withdrawn",
    }
    assert set(actions) == set(
        get_args(get_type_hints(d.PremiseCheckpoint)["action_taken"])
    )
    for action, why in actions.items():
        fields = checkpoint(root).to_dict()
        fields.update(
            action_taken=action,
            verdict="CONFIRMED" if action == "proceed" else "REFUTED",
        )
        rows.append(
            (
                event(f"premise-{action}", body=d.PremiseCheckpoint.from_dict(fields)),
                why,
            )
        )
    for item, _ in rows[1:]:
        db.append(item, expected_revision=0)
    gone = revoke(db, root).version
    rows.append(
        (
            d.Event(root.ref, gone.event_id, 2, ORIGIN, model.Withdrawal("revoked")),
            "withdrawn",
        )
    )
    with database.connection(db.root / "history", write=False) as conn:
        assert conn.execute("PRAGMA trusted_schema").fetchone() == (0,)
        actual = {
            eid: contract.CAUSE[tag]
            for eid, tag in conn.execute(
                "SELECT eid,tag FROM ev INDEXED BY pin_changes"
            )
        }
    assert actual == {item.event_id: why for item, why in rows}
    assert [contract.signal(item.body) for item, _ in rows] == [why for _, why in rows]
    assert not db.verify().problems


def test_a_record_outside_the_selected_facts_is_verified_by_the_audit(
    tmp_path: Path,
) -> None:
    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    original = db.append(
        event("source", body=observation(root)), expected_revision=0
    ).version
    for i in range(2, 8):
        db.append(
            event("source", body=observation(root), sequence=i), expected_revision=i - 1
        )
    with database.connection(db.root / "history", write=True) as conn:
        conn.execute("DELETE FROM ev WHERE rev=4")
    view = db.check_current(original)
    assert view.fate and view.fate.worst and view.fate.worst.cause == "replaced"
    assert db.verify().problems[0].reason == "incomplete_history"


def test_one_snapshot_during_withdrawal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.decisions import history

    db = store(tmp_path)
    v = db.append(event(), expected_revision=0).version
    child = db.append(event("source", body=observation(v)), expected_revision=0).version
    resolve = history.resolve

    def race(*args: Any) -> history.Fact:
        monkeypatch.setattr(history, "resolve", resolve)
        revoke(db, v)
        return resolve(*args)

    monkeypatch.setattr(history, "resolve", race)
    a, b = db.check_many((child, v))
    assert a.status == b.status == "current"
    assert a.fate and not a.fate.dependency and b.fate and not b.fate.worst
    old, retired = db.check_many((v, child))
    assert old.fate and old.fate.worst and retired.fate
    assert old.fate.worst == retired.fate.dependency


def test_scope_expiry_without_successor(tmp_path: Path) -> None:
    from harness_core import clock

    db = store(tmp_path)
    v = db.append(event(), expected_revision=0).version
    child = db.append(event("child", body=claim(v)), expected_revision=0).version
    assert isinstance(db.clock, clock.ManualClock)
    db.clock.set(clock.parse_utc_stamp(SCOPE.expires))
    scope, proof = db.check_many((v, child))
    assert scope.fate and scope.fate.scope_ended and scope.fate.expired
    assert scope.fate.first is scope.fate.worst is None
    assert proof.fate and proof.fate.parents[0].scope_ended
    assert not proof.fate.interruption


def test_clean_replacement_reaches_the_grandchild(tmp_path: Path) -> None:
    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    mid = db.append(event("mid", body=observation(root)), expected_revision=0).version
    leaf = db.append(event("leaf", body=claim(mid)), expected_revision=0).version
    fresh = db.append(event(sequence=2, generation=2), expected_revision=1).version
    v = db.check_current(leaf)
    assert v.invalidation == "stale_dependency"
    assert v.fate and v.fate.dependency == d.PinChange(fresh, "replaced")
    assert not v.fate.interruption
    assert v.fate.parents[0].parents[0].scope_ended


def test_selected_successor_must_have_a_valid_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_sqlite_store import corrupt_new_receipt

    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    original = db.append(
        event("source", body=observation(root)), expected_revision=0
    ).version

    with monkeypatch.context() as prior:
        corrupt_new_receipt(prior)
        change = db.append(
            event("source", body=observation(root), sequence=2), expected_revision=1
        ).version
    assert db.verify().problems[0].reason == "decision_identity"
    a, b, c = db.check_many((original, change, root))
    assert a.gaps == b.gaps == ("incomplete_history",)
    assert c.status == "current"


def test_one_query_seeks_the_change_index(tmp_path: Path) -> None:
    from harness_core.decisions import history

    db = store(tmp_path)
    db.append(event(), expected_revision=0)
    with database.connection(db.root / "history", write=False) as conn:
        plan = [
            r[-1]
            for r in conn.execute(
                "EXPLAIN QUERY PLAN " + history.SNAPSHOT,
                {"stream": db.root.name, "zero": "0" * 64, "families": "{}"},
            )
        ]
    seeks = [step for step in plan if "pin_changes" in step]
    # One parameterized seek per class/profile combination.
    assert seeks and all("SEARCH" in step for step in seeks)
    assert any(
        "tag=?" in step and "rev>?" in step and "rev<?" in step for step in seeks
    )
