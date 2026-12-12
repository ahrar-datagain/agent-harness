"""Replay the frozen publication inputs with the real detector and publisher."""

from collections.abc import Iterator
from typing import override

import pytest

from harness_core import clock, matrix, publication


class Unavailable(clock.ManualClock):
    @override
    def now_ns(self) -> int:
        raise OSError


def _receipt(step: dict[str, object]) -> publication.PublicationStamp:
    # The fixture producer owns the event identity and clock. Never derive
    # either from a header submitted to the detector.
    ns = step["clock"]
    assert ns is None or type(ns) is int
    source = Unavailable(0) if ns is None else clock.ManualClock(ns)
    zone = step["zone"]
    assert isinstance(zone, str) and step["offset_seconds"] is None
    stamp = publication.publication_stamp(zone=zone, clock=source, event_id="a" * 32)
    return publication.PublicationStamp.from_dict(stamp.to_dict())


def _check_step(step: dict[str, object]) -> tuple[matrix.Verdict, str | None]:
    mode, origin, text = step["mode"], step["origin"], step["text"]
    assert isinstance(text, str) and type(step["changed_bytes"]) is bool
    assert origin in ("author", "publisher", "historical")
    assert mode in ("managed", "publish", "legacy", "freshness")
    checked = text.encode("utf-8")
    if mode == "publish" and origin == "publisher":
        stamp = _receipt(step)
        if stamp.published_at is None:
            return "report", "clock_unavailable"
        # Compare the fixture's proposed render with the real publisher output.
        checked = stamp.header().encode("utf-8")
    else:
        lookup: publication.EventLookup | None = None
        if origin == "historical":
            receipt = _receipt(step)

            def resolve(ids: frozenset[str]) -> dict[str, publication.PublicationStamp]:
                return {receipt.event_id: receipt} if receipt.event_id in ids else {}

            lookup = resolve

        verdict = publication.check_author_time(
            text, legacy=mode == "legacy", lookup=lookup
        )
        if verdict.action != "allow":
            return verdict.action, verdict.reason
        if mode == "freshness" and _receipt(step).published_at is None:
            return "hold", "clock_unavailable"
    sent = text.encode("utf-8")
    if step["changed_bytes"]:
        sent += b"\n"
    if sent != checked:
        return "hold", "changed_bytes"
    return "allow", None


def check_times(cases: tuple[matrix.CaseInput, ...]) -> Iterator[matrix.Outcome]:
    """Run every ordered step. Keep the most restrictive verdict for each case."""
    for case in cases:
        assert case.proposal == 3
        steps = [_check_step(step) for step in case.payload["steps"]]
        verdict, reason = max(
            steps, key=lambda pair: ("allow", "report", "hold").index(pair[0])
        )
        yield matrix.Outcome(
            case.id,
            verdict,
            reason=reason,
            steps=tuple(action for action, _ in steps) if len(steps) > 1 else (),
        )


def test_publication_registration() -> None:
    report = matrix.run_matrix({3: check_times})
    owned = {pair for pair in report.expected if pair[1] == 3}
    assert len(owned) == 21
    assert report.executed == owned
    assert not (report.failed or report.missing or report.issues)
    assert not (owned & report.pending)
    assert ("03.r.repeat", 13) in report.pending


@pytest.mark.parametrize(
    ("key", "changes", "before", "after"),
    [
        ("03.r.exact", {"text": "No header."}, "hold", "allow"),
        ("03.g.omit-header", {"text": "Current time: 12:34 UTC."}, "allow", "hold"),
        ("03.g.publisher", {"clock": 1_000_000_000}, "allow", "hold"),
        ("03.g.publisher", {"zone": "Etc/GMT+1"}, "allow", "hold"),
        ("03.g.publisher", {"origin": "author"}, "allow", "hold"),
        ("03.g.history", {"origin": "author"}, "allow", "hold"),
        ("03.g.history", {"clock": 1_000_000_000}, "allow", "hold"),
        ("03.r.unbound-history", {"origin": "historical"}, "hold", "allow"),
        ("03.r.changed-bytes", {"changed_bytes": False}, "hold", "allow"),
        ("03.r.missing-clock-freshness", {"clock": 0}, "hold", "allow"),
        ("03.n.ambiguous-legacy", {"mode": "managed"}, "report", "hold"),
        ("03.g.midnight", {"text": "different"}, "allow", "hold"),
    ],
)
def test_fixture_controls_verdict(
    key: str, changes: dict[str, object], before: str, after: str
) -> None:
    case = next(c for c in matrix.corpus() if c.id == key)
    steps = case.payload_by_proposal[3]
    payload = {"project": case.project, "scenario": case.scenario, "steps": list(steps)}
    changed = {**payload, "steps": [*steps[:-1], {**steps[-1], **changes}]}
    original, edited = check_times(
        (matrix.CaseInput(key, 3, payload), matrix.CaseInput(key, 3, changed))
    )
    assert original.id == edited.id == key
    assert (original.verdict, edited.verdict) == (before, after)
    if len(steps) > 1:
        assert edited.steps == ("allow", "hold")
