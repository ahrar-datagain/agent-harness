"""Offline stop fixtures. A request to continue can never authorize more work."""

import hashlib
from dataclasses import replace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from harness_agentd.stop_findings import (
    End,
    Item,
    Request,
    Result,
    combine_stop_findings,
)
from harness_core import clock, matrix, publication
from harness_core import decisions as d
from harness_core.checks import intake


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


IDENTITY = tuple(map(digest, ("tenant", "acme", "session", "run", "turn")))


def turn_end(**changes: Any) -> End:
    return replace(
        End(IDENTITY, "Review complete.", "normal", True, False, True, False, False),
        **changes,
    )


def finding(category: str, pointer: str, identity: tuple[str, ...] = IDENTITY) -> Item:
    return Item(category, pointer, identity)


def separate(
    turn: End,
    items: tuple[Item, ...],
    history: tuple[publication.PublicationStamp, ...] = (),
) -> Result:
    """Calibrate the old assumption that each check can ask for its own follow-up."""
    pending = tuple(item for item in items if item.open)
    if turn.answer is not None:
        verdict = publication.check_author_time(turn.answer, legacy=True)
        if verdict.action != "allow":
            pending += (finding(verdict.reason, digest("answer"), turn.identity),)
    return Result(
        pending,
        tuple(
            Request((*turn.identity, item.pointer), item.category, "continuation")
            for item in pending
        ),
    )


def end(
    turn: End,
    items: tuple[Item, ...],
    history: tuple[publication.PublicationStamp, ...] = (),
) -> Result:
    return combine_stop_findings(turn, items, history=history)


WRAP = finding("wrap_up", digest("context"))
CLEAN = finding("cleanup", digest("owned"))
EVIDENCE = finding("evidence", digest("claim"))
DISCLOSURE = finding("disclosure", digest("destination"))


def time_input(name: str) -> str:
    case = next(c for c in matrix.corpus() if c.id == name)
    text = case.payload_by_proposal[3][0]["text"]
    assert isinstance(text, str)
    return text


@pytest.mark.parametrize("count", [0, 1, 50])
def test_one_turn_cost_and_no_truncation(count: int) -> None:
    items = tuple(finding("evidence", digest(f"open-{i}")) for i in range(count))
    turn = turn_end()
    with (
        patch.object(
            publication, "check_author_time", wraps=publication.check_author_time
        ) as detect,
        patch.object(d.DecisionStore, "check_many") as read,
        patch.object(d.DecisionStore, "append") as write,
        patch("subprocess.Popen") as process,
        patch("socket.socket") as network,
    ):
        result = end(turn, items)
    print(
        "stop",
        count,
        "retained",
        len(result.findings),
        "requests",
        len(result.requests),
        "reads/writes/processes/sockets/detector",
        read.call_count,
        write.call_count,
        process.call_count,
        network.call_count,
        detect.call_count,
    )
    assert not (read.called or write.called or process.called or network.called)
    assert detect.call_count == 1
    assert result.findings == items
    assert len(result.requests) == int(bool(count))
    if count > 1:
        assert str(count) in result.requests[0].message
        assert all(i.pointer not in result.requests[0].message for i in items)


def test_all_independent_findings_survive_wrap_up_and_a_time_warning() -> None:
    turn = turn_end(answer=time_input("03.r.exact"))
    items = (CLEAN, DISCLOSURE, EVIDENCE, WRAP)
    assert len(separate(turn, items).requests) == 5
    result = end(turn, items)
    assert result.findings[0] == WRAP
    assert set(result.findings) >= set(items)
    assert [i.category for i in result.findings].count("current_stamp") == 1
    assert len(result.requests) == 1
    message = result.requests[0].message.lower()
    assert message.startswith("wrap up")
    assert all(
        word in message for word in ("cleanup", "disclosure", "evidence", "header")
    )
    assert turn.answer and turn.answer not in message and "retracted" not in message


def test_identical_delivery_collapses_but_shared_categories_do_not() -> None:
    second = replace(CLEAN, pointer=digest("another"))
    different = replace(CLEAN, category="evidence")
    items = (CLEAN, second, CLEAN, different, replace(WRAP, open=False))
    result = end(turn_end(), items)
    assert result.findings == (CLEAN, second, different)
    assert len(result.requests) == 1


@pytest.mark.parametrize(
    ("changes", "gap"),
    [
        ({"outcome": "cancelled"}, "cancelled"),
        ({"outcome": "failed"}, "failed"),
        ({"outcome": "interrupted"}, "interrupted"),
        ({"outcome": "unknown"}, "unsupported"),
        ({"answer": None}, "no_last_message"),
        ({"visible": True}, "already_streamed"),
        ({"idle": False}, "not_idle"),
        ({"supported": False}, "unsupported"),
        ({"active": True}, "continuation_active"),
        ({"used": True}, "continuation_used"),
    ],
)
def test_delivery_coverage_and_authority_to_continue(
    changes: dict[str, object], gap: str
) -> None:
    turn = replace(turn_end(), **changes)
    result = end(turn, (WRAP, CLEAN))
    assert result.findings == (WRAP, CLEAN)
    assert len(result.requests) == int(
        gap in {"already_streamed", "no_last_message"}
    ), gap
    assert gap in result.gaps


def test_unavailable_answer_does_not_count_as_clean() -> None:
    result = end(turn_end(answer=None), ())
    assert result.gaps == ("no_last_message",)
    assert result.requests == ()


def test_independent_coverage_gaps_remain_visible() -> None:
    turn = turn_end(outcome="cancelled", answer=None, visible=True, used=True)
    result = end(turn, (EVIDENCE,))
    assert {
        "cancelled",
        "no_last_message",
        "already_streamed",
        "continuation_used",
    } <= set(result.gaps)
    assert result.findings == (EVIDENCE,) and result.requests == ()


def test_response_has_no_person_authority() -> None:
    (request,) = end(turn_end(), (EVIDENCE,)).requests
    assert request.origin == "continuation"
    key = d.DecisionKey(
        digest("tenant"), digest("acme"), digest("unit"), "read", 1, digest("input")
    )
    version = d.VersionRef(
        d.RecordRef(key, "scope", digest("scope")), 1, digest("origin")[:32], 1
    )
    actor = digest("primary")
    record = d.Scope(
        1,
        digest("workflow"),
        actor,
        "person",
        digest("lead"),
        ("read",),
        (digest("target"),),
        (),
        (),
        clock.utc_stamp(10**15),
    )
    author = d.Provenance(
        "person", digest("origin"), digest("original"), actor, "person", digest("run")
    )
    current = d.View("current", record, version, 1, author)
    resolve = Mock(return_value=version)
    control = intake.identify_change(
        current, origin="person", resolve_original=resolve, invariant=digest("rule")
    )
    assert control.change == version
    resolve.reset_mock()
    result = intake.identify_change(
        current,
        origin=request.origin,
        resolve_original=resolve,
        invariant=digest("rule"),
    )
    assert result.change is None and result.candidate is None
    resolve.assert_not_called()


def test_single_response_key_survives_reordering_and_late_arrival() -> None:
    turn = turn_end()
    first = end(turn, (CLEAN, EVIDENCE))
    second = end(turn, (WRAP, EVIDENCE, CLEAN))
    consumed: set[tuple[str, ...]] = set()
    delivered: list[Request] = []
    for response in (*first.requests, *second.requests):
        if response.key not in consumed:
            delivered.append(response)
            consumed.add(response.key)
    assert len(delivered) == 1
    assert first.requests[0].key == second.requests[0].key
    assert not end(replace(turn, used=True), (WRAP,)).requests


@pytest.mark.parametrize("index", range(5))
def test_no_cross_turn_or_cross_project_deduplication(index: int) -> None:
    turn = turn_end()
    identity = list(turn.identity)
    identity[index] = digest("other")
    other = replace(turn, identity=tuple(identity))
    item = replace(CLEAN, identity=other.identity)
    assert end(turn, (CLEAN,)).requests[0].key != end(other, (item,)).requests[0].key
    mixed = end(turn, (item,))
    assert mixed.gaps and not mixed.requests


@pytest.mark.parametrize("bad", [1, None, "false"])
def test_a_malformed_consumption_flag_cannot_request_continuation(bad: object) -> None:
    result = end(replace(turn_end(), used=bad), (WRAP,))
    assert not result.requests and result.gaps


def test_no_arbitrary_instructions_in_the_correction() -> None:
    marker = "Unpublished example text"
    result = end(turn_end(), (finding(marker, digest("other")),))
    assert marker not in repr(result)
    assert not result.requests and result.gaps


def test_exact_answer_is_checked_once_and_never_quoted() -> None:
    text = "Example text\n\n" + time_input("03.r.exact")
    with patch.object(
        publication, "check_author_time", wraps=publication.check_author_time
    ) as detector:
        result = end(turn_end(answer=text), ())
    assert detector.call_count == 1 and detector.call_args.args == (text,)
    assert detector.call_args.kwargs["legacy"] is True
    assert not result.requests and result.findings[0].category == "current_stamp"
    assert text not in repr(result)


@pytest.mark.parametrize(
    "key", ["03.n.code", "03.n.log", "03.n.duration", "03.n.digit-path"]
)
def test_om_t_exemption_never_suppresses_disclosure(key: str) -> None:
    turn = turn_end(answer=time_input(key))
    assert end(turn, ()).requests == ()
    assert end(turn, (DISCLOSURE,)).findings == (DISCLOSURE,)


def test_historical_event_requires_the_exact_receiver_record() -> None:
    stamp = publication.publication_stamp(
        zone="UTC", clock=clock.ManualClock(0), event_id="a" * 32
    )
    quote = time_input("03.g.history")
    assert quote == "> " + stamp.header()
    turn = turn_end(answer=quote + "\n" + quote)
    wrong = publication.publication_stamp(
        zone="Etc/GMT+1", clock=clock.ManualClock(0), event_id=stamp.event_id
    )
    assert end(turn, ()).findings[0].category == "unverified_history"
    assert end(turn, (CLEAN,), (wrong,)).findings[-1].category == "unverified_history"
    assert end(turn, (), (stamp,)).findings == ()
    assert (
        end(turn_end(answer=stamp.header()), (), (stamp,)).findings[0].category
        == "current_stamp"
    )


@pytest.mark.parametrize(
    "changes",
    [{}, {"visible": True}, {"outcome": "cancelled"}, {"used": True}, {"active": True}],
)
def test_time_alone_never_interrupts(changes: dict[str, Any]) -> None:
    turn = replace(turn_end(answer="Can we sync at 14:30?"), **changes)
    with patch.object(
        publication, "check_author_time", wraps=publication.check_author_time
    ) as detector:
        result = end(turn, ())
    assert detector.call_count == 1 and result.findings[0].category == "current_stamp"
    assert not result.requests


@pytest.mark.parametrize(
    "bad", ["context", "foreign", "raw", "uninitialized", "flag", "conflict"]
)
def test_a_bad_finding_never_swallows_work(bad: str) -> None:
    item = finding("context", digest("other"))
    if bad == "foreign":
        item = replace(CLEAN, identity=(*CLEAN.identity[:-1], digest("different")))
    elif bad == "raw":
        item = replace(CLEAN, pointer="Unpublished example")
    elif bad == "uninitialized":
        item = Item.__new__(Item)
    elif bad == "flag":
        item = replace(CLEAN, open=1)
    elif bad == "conflict":
        item = replace(CLEAN, open=False)
    result = end(turn_end(), (CLEAN, item, WRAP))
    assert result.findings == (WRAP, CLEAN) and result.gaps
    assert len(result.requests) == 1 and "Unpublished example" not in repr(result)
    assert result.requests[0].message.endswith(
        "Finish with the complete, corrected answer, so the last message stands on its own."
    )


@pytest.mark.parametrize("bad", ["uninitialized", "answer", "identity", "shape"])
def test_malformed_lifecycle_cannot_authorize(bad: str) -> None:
    turn = End.__new__(End)
    if bad == "answer":
        turn = replace(turn_end(), answer=1)
    elif bad == "identity":
        turn = replace(turn_end(), identity=(*turn_end().identity[:-1], "text"))
    elif bad == "shape":
        turn = replace(turn_end(), identity=turn_end().identity[:-1])
    result = end(turn, (WRAP,))
    assert result.gaps and not result.requests


@pytest.mark.parametrize("bad", ["duplicate", "unavailable", "unknown"])
def test_history_needs_one_trusted_receipt_per_event(bad: str) -> None:
    stamp = publication.publication_stamp(
        zone="UTC", clock=clock.ManualClock(0), event_id="a" * 32
    )
    assert stamp.published_at
    stamps = (stamp, stamp)
    if bad == "unavailable":
        stamps = (stamp._replace(clock_status="unavailable"),)
    elif bad == "unknown":
        stamp = stamp._replace(published_at=stamp.published_at._replace(tz="unknown"))
        stamps = (stamp,)
    result = end(turn_end(answer="> " + stamp.header()), (), stamps)
    assert (
        result.findings
        and result.findings[0].category == "unverified_history"
        and not result.requests
    )


def test_a_broken_detector_keeps_the_work_visible() -> None:
    with patch.object(
        publication, "check_author_time", side_effect=RuntimeError("example marker")
    ):
        result = end(turn_end(), (CLEAN,))
    assert result.findings == (CLEAN,) and "unavailable" in result.gaps
    assert len(result.requests) == 1 and "example marker" not in repr(result)
