"""The inventory and controlled checker exercise the runner. They confer no product readiness."""

import dataclasses
import hashlib
from collections.abc import Iterable
from importlib.resources import files

import pytest

from harness_core import matrix as m

PIN = "4edff5960cb360ef5f8ea63ea4214e77cb65f8976b7a8c994392e45329538460"


def test_inventory() -> None:
    raw = files(m).joinpath("inventory.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == PIN
    cases = m.corpus()
    assert {p for c in cases for p in c.proposals} == set(range(1, 18))
    assert {case.project for case in cases} == {"acme", "example"}
    for proposal in range(1, 18):
        assert {c.kind for c in cases if c.id.startswith(f"{proposal:02}.")} == {
            "red",
            "positive",
            "near_miss",
        }
    for fault in m.Fault:
        assert {"red", "positive"} <= {c.kind for c in cases if c.fault_kind == fault}
    assert len(m.Fault) == 14
    ids = {c.id: c for c in cases}
    assert ids["15.r.union-isolation"].proposals == (5, 6, 11, 15)
    assert ids["15.r.assumed-interval"].proposals == (5, 11, 15)
    assert ids["03.r.repeat"].proposals == (3, 13)
    assert ids["11.r.late"].proposals == (11, 15)
    assert ids["15.r.scope-cut"].proposals == (9, 11, 15)
    assert ids["15.r.stale-process"].proposals == (4, 15)
    assert ids["16.r.other"].proposals == (16,)
    assert ids["15.r.worst-combination"].proposals == (5, 6, 15)
    assert {
        "15.g.raise-cost",
        "15.g.writer-refutes",
        "15.g.remove-generator",
    } <= ids.keys()
    for c in cases:
        assert set(c.expected) == set(c.proposals)
        if 3 in c.proposals:
            for step in c.payload_by_proposal[3]:
                assert set(step) == {
                    "text",
                    "mode",
                    "clock",
                    "zone",
                    "offset_seconds",
                    "origin",
                    "changed_bytes",
                }


def test_pending_without_checker_or_input() -> None:
    report = m.run_matrix({})
    assert report.state == "pending" and not report.ready
    assert report.expected == report.pending and not report.executed
    assert set(report.cases.values()) == {"pending"}
    calls: list[int] = []

    def controlled(batch: tuple[m.CaseInput, ...]) -> Iterable[m.Outcome]:
        assert len({c.proposal for c in batch}) == 1
        calls.append(batch[0].proposal)
        lookup = {c.id: c for c in m.corpus()}
        for c in batch:
            assert set(c.payload) == {"project", "scenario", "steps"}
            yield lookup[c.id].expected[c.proposal]

    partial = m.run_matrix({3: controlled})
    assert calls == [3]
    assert partial.executed and partial.state == "pending" and not partial.failed
    assert partial.cases["03.r.plus60"] == "pass"
    assert partial.cases["03.r.repeat"] == "pending"


@pytest.mark.parametrize(
    "defect", ["removed", "duplicate", "extra", "expectation", "absent"]
)
def test_inventory_changed(monkeypatch: pytest.MonkeyPatch, defect: str) -> None:
    cases = list(m.corpus())
    if defect == "removed":
        del cases[1]
    elif defect == "duplicate":
        cases.append(cases[1])
    elif defect == "extra":
        cases.append(dataclasses.replace(cases[1], id="03.r.other"))
    elif defect == "expectation":
        cases[1] = dataclasses.replace(
            cases[1], expected={3: m.Outcome(cases[1].id, "hold")}
        )
    else:
        cases.clear()
    monkeypatch.setattr(m, "corpus", lambda: tuple(cases))
    report = m.run_matrix({})
    assert report.state == "fail" and not report.ready


@pytest.mark.parametrize(
    "defect",
    [
        "skipped",
        "extra",
        "duplicate",
        "throw",
        "wrong",
        "effects",
        "reason",
        "counts",
        "steps",
        "pending",
    ],
)
def test_execution_reconciled(defect: str) -> None:
    exact = {c.id: c.expected[3] for c in m.corpus() if 3 in c.proposals}

    def faulty(batch: tuple[m.CaseInput, ...]) -> Iterable[m.Outcome]:
        for case in batch:
            observed = exact[case.id]
            if case.id == "03.r.repeat":
                if defect == "skipped":
                    continue
                if defect == "throw":
                    raise RuntimeError("sensitive exception")
                if defect == "extra":
                    yield m.Outcome("03.r.unknown", "hold")
                if defect == "duplicate":
                    yield observed
                if defect == "wrong":
                    observed = dataclasses.replace(observed, verdict="allow")
                if defect == "effects":
                    observed = dataclasses.replace(observed, effects=("published",))
                if defect == "reason":
                    observed = dataclasses.replace(observed, reason="other")
                if defect == "counts":
                    observed = dataclasses.replace(observed, counts=(("sends", 1),))
                if defect == "steps":
                    assert len(observed.steps) >= 2
                    observed = dataclasses.replace(observed, steps=observed.steps[1:])
                if defect == "pending":
                    yield object()  # pyright: ignore[reportReturnType]
                    continue
            yield observed

    report = m.run_matrix({3: faulty})
    assert report.state == "fail" and report.pending and not report.ready
    assert "sensitive exception" not in repr(report)
    if defect == "skipped":
        assert ("03.r.repeat", 3) in report.missing
    elif defect == "duplicate":
        assert ("03.r.repeat", 3) in report.duplicate
    elif defect == "extra":
        assert ("03.r.unknown", 3) in report.unexpected
    else:
        assert report.cases["03.r.repeat"] == "fail"


def test_every_required_participant(monkeypatch: pytest.MonkeyPatch) -> None:
    cases = m.corpus()
    full = tuple(
        dataclasses.replace(
            case,
            payload_by_proposal={p: ({"synthetic": True},) for p in case.proposals},
        )
        for case in cases
    )
    monkeypatch.setattr(m, "corpus", lambda: full)
    outcomes = {(c.id, p): c.expected[p] for c in full for p in c.proposals}

    def controlled(batch: tuple[m.CaseInput, ...]) -> Iterable[m.Outcome]:
        return [outcomes[c.id, c.proposal] for c in batch]

    registry = {p: controlled for p in range(1, 18)}
    result = m.run_matrix(registry)
    assert (
        result.ready and result.state == "pass" and result.executed == result.expected
    )
    assert result.cases["15.r.union-cost"] == "pass"
    del registry[5]
    assert m.run_matrix(registry).cases["15.r.union-cost"] == "pending"


def test_reject_invalid_bindings_and_external_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = files(m).joinpath("inventory.json").read_bytes()
    assert m.run_matrix({}, expected_inventory=raw).state == "pending"
    assert m.run_matrix({}, expected_inventory=b"{}").state == "fail"
    assert m.run_matrix({99: lambda batch: ()}).state == "fail"
    cases = list(m.corpus())
    index = next(i for i, c in enumerate(cases) if c.id == "03.r.repeat")
    cases[index] = dataclasses.replace(cases[index], payload_by_proposal={3: None})  # pyright: ignore[reportArgumentType]
    monkeypatch.setattr(m, "corpus", lambda: tuple(cases))
    assert m.run_matrix({3: lambda batch: ()}).state == "fail"


def test_counter_order_is_not_a_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    cases = list(m.corpus())
    i = next(i for i, c in enumerate(cases) if c.id == "17.g.changed-proof")
    selected = cases[i]
    expected = selected.expected[17]
    reversed_counts = dataclasses.replace(expected, counts=expected.counts[::-1])
    cases[i] = dataclasses.replace(
        selected, payload_by_proposal={17: ({"synthetic": True},)}
    )
    monkeypatch.setattr(m, "corpus", lambda: tuple(cases))

    def check(batch: tuple[m.CaseInput, ...]) -> Iterable[m.Outcome]:
        by_id = {c.id: c.expected[17] for c in cases if 17 in c.proposals}
        return [reversed_counts if c.id == selected.id else by_id[c.id] for c in batch]

    assert m.run_matrix({17: check}).cases[selected.id] == "pass"
    assert (
        dataclasses.replace(selected, expected={17: reversed_counts}).fingerprint()
        == selected.fingerprint()
    )
    assert expected == reversed_counts
    assert expected != dataclasses.replace(expected, counts=expected.counts[:-1])
    assert expected != dataclasses.replace(expected, counts=(("generation", 0),))
    for field in ("steps", "effects"):
        original = dataclasses.replace(expected, **{field: ("allow", "hold")})
        assert original != dataclasses.replace(original, **{field: ("hold", "allow")})
