"""When somebody looks again for a thread that has stopped. All of it is invented, and nothing asks a real T3."""

import time
from collections.abc import Collection
from typing import Final

import pytest
from tests.test_desk import Desk
from tests.test_desk import later as later
from tests.test_desk import lead as lead
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_waiting import queue as queue

from harness_core import desk, stays, stopped, who_hears
from harness_core.desk import Ask, World
from harness_core.who_hears import Hears

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

NOW: Final = 1_000_000.0
HOUR: Final = 3600
LEAD: Final = ("here", "mcp:alpha")
ASK: Final = Ask(
    *("0a0a0a", ("here", "mcp:beta"), "ORDERS", LEAD, desk.WORD),
    *("Blue?", "Green", NOW - 60, 0, NOW - 60),
)
OWNER: Final = Hears(None, who_hears.OWNER, "", [], HOUR)


def next_look(
    monkeypatch: pytest.MonkeyPatch,
    told: dict[tuple[str, str], float],
    *open_: tuple[Ask, Hears],
) -> float:
    """Seconds from now, with these open and that told before. 0 if nobody looks again."""

    def asked(*_: object) -> list[float]:
        return []

    def before(*_: object) -> dict[tuple[str, str], float]:
        return told

    def unheard(_: World) -> Collection[tuple[Ask, Hears]]:
        return open_

    monkeypatch.setattr(stopped, "_asked_for", asked)
    monkeypatch.setattr(stopped, "_told", before)
    monkeypatch.setattr(stopped, "_unheard", unheard)
    at = stopped._next(None, World("here", NOW), NOW)  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    return at and at - NOW


def test_the_owner_is_told_no_sooner_than_it_is_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert next_look(monkeypatch, {}) == 0, "nobody waits for anything"
    assert next_look(monkeypatch, {}, (ASK, OWNER)) == HOUR - 60


def test_nobody_looks_again_for_what_the_owner_knows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    told = {(stopped.OWNER, f"owner:{ASK.id}"): NOW - 5}
    assert next_look(monkeypatch, told, (ASK, OWNER)) == 0


@pytest.mark.parametrize(
    ("what", "left"),
    [
        ("deaf", HOUR),
        ("tried:woke", who_hears.AGAIN_S),
        ("tried:owner", who_hears.AGAIN_S),
    ],  # fmt: skip
)
def test_what_went_wrong_is_tried_again(
    monkeypatch: pytest.MonkeyPatch, what: str, left: int
) -> None:
    who = stopped.OWNER if what == "tried:owner" else "mcp:alpha"
    assert next_look(monkeypatch, {(who, what): NOW - 10}) == left - 10


@pytest.mark.parametrize("night", ["begins", "ends"])
def test_a_phone_that_waits_for_more_waits_as_long_as_it_is_night(
    monkeypatch: pytest.MonkeyPatch, night: str
) -> None:
    def together(now: float) -> int:
        return 900 if (now >= NOW) == (night == "begins") else 300

    monkeypatch.setattr(stopped, "_together", together)
    assert next_look(monkeypatch, {("", "ring"): NOW - 60}) == 840


def test_what_was_asked_for_is_over_with_the_look_at_that_time(lead: Desk) -> None:
    state, now = lead.on.config.state, time.time()
    stopped.look_again(state, "a", now - 1)
    stopped.look_again(state, "b", now + HOUR)
    for left in ([now - 1, now + HOUR], [now + HOUR]):
        assert sorted(stopped._asked_for(state, now)) == left  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(("else_", "left"), [(0, 300), (HOUR, 300), (60, 60)])
def test_whoever_could_not_wake_somebody_tries_it_soon(
    lead: Desk, monkeypatch: pytest.MonkeyPatch, else_: int, left: int
) -> None:
    state, now = lead.on.config.state, time.time()
    lead.on.look()

    def cannot(*_: object) -> str:
        return "T3 can't be read."

    def next_(*_: object) -> float:
        return else_ and now + else_

    monkeypatch.setattr(stopped, "_tells", cannot)
    monkeypatch.setattr(stopped, "_next", next_)
    stopped.tells(state, now)
    assert stopped.alarm(state).stat().st_mtime == pytest.approx(now + left, abs=1)


def test_nobody_is_told_with_the_old_code(
    lead: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead.on.look()
    stopped.look_again(lead.on.config.state, "a", time.time() + HOUR)
    stopped.alarm(lead.on.config.state).unlink()
    monkeypatch.setattr(stays, "touched", lambda: True)
    stopped.tells(lead.on.config.state, time.time())
    assert not stopped.alarm(lead.on.config.state).exists()
    monkeypatch.setattr(stays, "touched", lambda: False)
    stopped.tells(lead.on.config.state, time.time())
    assert stopped.alarm(lead.on.config.state).exists()


@pytest.mark.parametrize(
    ("how", "sees"),
    [
        (who_hears.WAKE, True),
        (who_hears.UNKNOWN, True),
        (who_hears.STEP, False),
        (who_hears.LATER, False),
    ],
)
def test_a_person_sees_only_what_nobody_brings_to_a_lead(
    monkeypatch: pytest.MonkeyPatch, how: str, sees: bool
) -> None:
    """A lead who works reads it at their next step, though it is an hour old."""

    def news(*_: object) -> Hears:
        return Hears(LEAD, how, "", [])

    monkeypatch.setattr(who_hears, "news", news)
    world, old = World("here", NOW), ASK._replace(when=NOW - HOUR)
    assert who_hears.nobody_yet(world, old) == sees
    assert not who_hears.nobody_yet(world, ASK), "not before an hour is over"


def test_a_thread_that_has_gone_leaves_nothing_behind(lead: Desk) -> None:
    """Else it would still count when it last did something."""
    lead.on.look()
    world = desk.world(lead.on.config.state, lead.on.id)
    gone = lead.on.id, "mcp:gone"
    world.last[gone], world.states[gone] = 5.0, "running"
    world.last["other", "mcp:gone"] = 5.0
    assert who_hears.fresh(world)
    assert gone not in world.last and gone not in world.states
    assert ("other", "mcp:gone") in world.last
