"""Threads that have stopped although somebody waits for them, and unread work that wakes a resting lead.

T3 tells a lead how a task ended that it has delegated. Of a thread that was launched it tells how the first turn ended, and
nothing after that. So ten threads stood still for a night, and nobody heard of it.

T3 itself notes why a turn has failed. `read` takes that along to the other machines, and it lies on the desk of the lead,
who reads it between two steps. `tells` is for a lead that takes no step: it is woken once. If the lead has stopped too, the
owner hears of it. No model is asked for any of it, so it also works while no account has room left.

Looks come from the hooks of agents that work. When everybody rests there are none, and that is when it matters. So as long as
something is still to come, one process sleeps on this machine until then (`sleeps`), and starts the next look.

Nothing here touches an account. Whoever looks after the accounts does that. `goes_on` lets a thread go on whose account is
empty, and only that."""

import json
import os
import re
import sqlite3
import subprocess
import time
from collections import defaultdict
from collections.abc import Collection, Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Final

from harness_core import (
    credential_text,
    desk,
    files,
    goes_on,
    migration_view,
    neighbours,
    readings,
    stays,
    t3_runs,
    threads,
    who_hears,
    words,
)
from harness_core.desk import Ask, World
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.threads import Address
from harness_core.who_hears import Hears

STEP_S: Final = 5
LONG_S: Final = 20
"""If T3 is slow, no more are told in one go after so long. The others come at the next look."""
PHONE_S: Final = 180
"""The owner's phone asks every 90 seconds, and the command gives it 150."""
TOGETHER_S: Final = 300
"""So long the owner's phone waits for more of the same moment, so that it rings once for all of it."""
NIGHT_S: Final = 900
"""The same between 23:00 and 7:00, as long as `account-helper` waits then with its own."""

_RUNS: Final = "orchestration_v2_projection_runs"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _RUNS: {
        **dict.fromkeys(("run_id", "thread_id", "status", "completed_at"), "TEXT"),
        **{"payload_json": "TEXT", "ordinal": "INTEGER"},
    }
}
_INDEXES: Final = {_RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal")}
# Apart from the others, so that it is said that a thread has stopped if only the reason can't be read.
_WHY_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _ITEMS: {
        **dict.fromkeys(("run_id", "type", "payload_json"), "TEXT"),
        "ordinal": "INTEGER",
    }
}
_WHY_INDEXES: Final = {_ITEMS + "_run_ordinal_idx": ("run_id", "ordinal")}
_FUNCTIONS: Final = (
    *("coalesce", "json_array", "json_extract", "json_group_array", "json_valid"),
)


def _json(row: str, *names: str) -> str:
    wanted = ", ".join(f"'$.{name}'" for name in names)
    return f"CASE WHEN json_valid({row}.payload_json) THEN json_extract({row}.payload_json, {wanted}) END"


# Every message to a thread that stands still begins a turn that fails as well. These are the ones since it last ended one well,
# the newest first.
_ROW: Final = f"""
    SELECT json_group_array(json_array(f.run_id, f.completed_at)) FROM (
      SELECT x.run_id, x.completed_at FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
       WHERE x.thread_id = r.thread_id AND x.status = 'failed' AND x.ordinal <= r.ordinal AND x.ordinal > coalesce((
             SELECT y.ordinal FROM {_RUNS} y INDEXED BY {_RUNS}_thread_ordinal_idx
              WHERE y.thread_id = r.thread_id AND y.status <> 'failed' AND y.ordinal < r.ordinal AND {threads.began("y")}
              ORDER BY y.ordinal DESC LIMIT 1), -1)
       ORDER BY x.ordinal DESC) f
"""
_LAST: Final = f"""
    SELECT r.thread_id, ({_ROW}), {_json("r", "providerInstanceId")}
      FROM json_each(?) k CROSS JOIN {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx ON r.thread_id = k.value
     WHERE r.status = 'failed' AND r.ordinal = (
           SELECT x.ordinal FROM {_RUNS} x INDEXED BY {_RUNS}_thread_ordinal_idx
            WHERE x.thread_id = r.thread_id AND {threads.began("x")} ORDER BY x.ordinal DESC LIMIT 1)
"""
_WHY: Final = f"""
    SELECT k.value, {goes_on.did_work("k.value")}, (
           SELECT {_json("i", "failure.class", "failure.message", "failure.resetAt")}
             FROM {_ITEMS} i INDEXED BY {_ITEMS}_run_ordinal_idx
            WHERE i.run_id = k.value AND i.type = 'error' ORDER BY i.ordinal DESC LIMIT 1)
      FROM json_each(?) k
"""
_ERROR: Final = "Its last turn ended with an error"
_LINK: Final = re.compile(r"://|@")
_SENTENCE: Final = re.compile(r"(?<=[.!?])\s+")


def _seconds(said: object) -> float:
    with suppress(TypeError, ValueError):
        return datetime.fromisoformat(str(said)).timestamp()
    return 0.0


def _reason(failure: str | None, by: object) -> tuple[str, str, float]:
    """The kind, a sentence, and when there is room again."""
    class_, message, again = json.loads(failure or "[null, null, null]")
    if class_ == "usage_limit":
        whose = goes_on.NAMES.get(str(by)) or threads.one_line(by, 40) or "The provider"
        return desk.LIMIT, f"{whose}'s account has no room left", _seconds(again)
    # The words of a provider. An address in them helps nobody here, and what looks like a secret goes nowhere.
    words = _SENTENCE.split(message) if isinstance(message, str) else []
    said = threads.one_line(" ".join(x for x in words if not _LINK.search(x)), 160)
    known = f"{_ERROR}: {said}" if said and not credential_text.find(said) else _ERROR
    return desk.STOPPED, known, 0.0


def read(found: Collection[threads.Thread], state: Path, now: float) -> list[Row]:
    """The open threads of this machine whose last turn ended with an error, for the desks of their leads. A reader that `fresh_readers` has
    begun is none of them: another one begins in its place, and whoever wakes the first one gets two."""
    found = [one for one in found if not one.id.startswith(readings.OURS)]
    names = {one.id: one.title for one in found}
    failed = {
        one.id: one
        for one in found
        if one.state == "failed" and one.last > now - desk.KEPT_S
    }
    went = goes_on.gone_on(state, now)
    if not failed and not went:
        return []
    here = threads.machine()
    world = desk.world(state, here)
    rows: list[Row] = []
    for one, stood, whom, since in went:
        if one in names and one not in failed:
            about = {"id": desk.key(one, f"went\n{since}")[:6], "thread": one, "unit": desk.unit_of(names[one])}  # fmt: skip
            rows.append(about | {"kind": desk.WENT, "text": whom, "at": since, "resets": stood, "to": _giver(world, one)})  # fmt: skip
    open_ = {
        name: one
        for name, one in failed.items()
        # T3 brings the end of its own children to whoever delegated them. If that one can't hear it, somebody else does.
        if not one.finished
        or who_hears.of(world, (here, name), waited=now - one.last).whom
        != (here, one.parent)
    }
    if not open_:
        return rows
    told = goes_on.said(state)
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        ended = [
            (thread, json.loads(row), by)
            for thread, row, by in db.execute(_LAST, (json.dumps([*open_]),))
        ]
    why: dict[str, str | None] = {}
    worked: set[str] = set()
    with (
        suppress(OSError, sqlite3.Error, HarnessError),
        t3_runs.table_reader(_WHY_COLUMNS, _WHY_INDEXES, functions=_FUNCTIONS) as db,
    ):
        runs = [run for _, row, _ in ended for run, _ in row]
        for run, did, failure in db.execute(_WHY, (json.dumps(runs),)):
            why[run] = failure
            if did:
                worked.add(run)
    typed: dict[str, float] = {}
    with suppress(OSError, sqlite3.Error, HarnessError):
        typed = goes_on.typed([thread for thread, _, _ in ended])
    for thread, row, by in ended:
        kind, text, resets = _reason(why.get(row[0][0]), by)
        # The same as long as it stands still for the same reason, so its lead is woken once. A new name changes nothing.
        first, at = row[0]
        its = None
        for run, when in row:
            other = _reason(why.get(run), by)
            if kind == desk.LIMIT:
                # A turn that did work begins a new wait if the account ran out in that turn.
                if other[0] == desk.LIMIT:
                    first, at = run, when
                    its = its or told.get(run)
                if run in worked:
                    break
                continue
            if (other[1], other[2] // 3600) != (text, resets // 3600):
                break
            first, at = run, when
        at_ = _seconds(at) or open_[thread].last
        more: Row = {}
        news = f"{text}\n{resets // 3600}"
        if kind == desk.LIMIT:
            # Before anybody has decided about it, it may still go on by itself.
            its = its or goes_on.Said(at_ + goes_on.LATE_S, "", True)
            more = {"until": its.until, "goes": its.goes, "to": _giver(world, thread)}
            more["text"] = f"{text}, and {its.why}" if its.why else text
            if at := typed.get(thread):
                more["text"] += f". Its user has written to it at {desk.clock(at)}, and nobody has read that yet"  # fmt: skip
            more["ways"], more["word"] = [*its.ways], its.goes
            news += "\nways" if its.opened else ""
            news += f"\nsaid {its.answers}" if its.answers else ""
        rows.append(
            {
                # Why it waits is no news of its own. That there is a way for a reader is, the first time.
                "id": desk.key(f"{thread}\n{first}", news)[:6],
                "thread": thread,
                "unit": desk.unit_of(open_[thread].title),
                **{"kind": kind, "text": text, "resets": resets, "at": at_, **more},
            }
        )
    return rows


def _giver(world: World, thread: str) -> str:
    """Whoever wrote to a thread last. Empty if nobody did for a day. Whether they hear it beside its lead is decided where they
    are."""
    its = [(when, sender) for (to, sender), when in world.heard.items() if to == thread != sender[1]]  # fmt: skip
    return "\t".join(max(its)[1]) if its else ""


# ---- Who takes no step hears of it --------------------------------------------------------------------------------------


def _phone() -> Path:
    """The way of whoever looks after the accounts to the owner's phone."""
    # Only there, and never by `PATH`: a test with a home of its own must not ring a real phone.
    return Path.home() / ".local/bin/account-helper"


def tell_owner(state: str, text: str, *ids: str) -> None:
    """In a process of its own: the command waits until a phone has shown it. If none has, the next one that looks tries it
    again with the same key, and nobody is told twice."""
    why, began = "account-helper can't be started", time.time()
    try:
        done = subprocess.run(
            [str(_phone()), "tell", "--key", f"desk-{ids[0]}", text],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=PHONE_S,
        )
        why = f"account-helper ended with {done.returncode}" if done.returncode else ""
    except subprocess.TimeoutExpired:
        why = f"account-helper gave no answer within {PHONE_S // 60} minutes"
    except OSError, subprocess.SubprocessError:
        pass
    now = time.time()
    if not why:
        who_hears.claimed(Path(state), OWNER, "owner", ids, now)
        with desk.writing(Path(state)) as db:
            # What comes from now on belongs to the next moment, which may have begun already.
            db.execute("DELETE FROM desk_told WHERE thread = ? AND what = 'ring' AND at < ?", (OWNER, began))  # fmt: skip
    _blind(Path(state), "phone", f"The owner's phone has not shown it yet ({why}). It is tried again every 10 minutes." if why else "", now)  # fmt: skip


OWNER: Final = ""
"""Under this name it is noted what the owner has been told."""


def _due(ask: Ask) -> float:
    """When it has waited long enough. A message may still be on its way, which whoever asks sends as well. A piece that comes back from the
    main line has none."""
    if ask.sender[1].startswith(desk.LANDS):
        return ask.when
    return ask.when + (desk.UNREAD_S if ask.kind in desk.KINDS else desk.STOOD_S)


def _unheard(world: World) -> list[tuple[Ask, Hears]]:
    """What is open and has not been read by whoever hears of it now, the oldest first."""
    found: list[tuple[Ask, Hears]] = []
    for ask in sorted(world.asks, key=lambda ask: ask.when):
        # That a thread has gone on wakes nobody.
        if (
            ask.kind != desk.WENT
            and world.open(ask)
            and world.at - ask.when < who_hears.OLD_S
        ):
            hears = world.hears(ask)
            if not hears.whom or not world.read(ask, hears.whom):
                found.append((ask, hears))
    return found


def _ready(world: World) -> list[tuple[desk.Line, Address]]:
    """Only the lead's own machine can wake them. Check the newest state even if an older one was ready."""
    found: list[tuple[desk.Line, Address]] = []
    for line in world.latest():
        if (
            not line.ready
            or world.mark(line.key).over >= line.at
            or world.at - line.when >= who_hears.OLD_S
        ):
            continue
        hears = world.hears(line)
        if (
            hears.how == who_hears.WAKE
            and hears.whom
            and _acts_for(world, line.sender, hears)
            and not world.read(line, hears.whom)
        ):
            found.append((line, hears.whom))
    return found


def _acts(world: World, ask: Ask, hears: Hears) -> bool:
    """Whether this machine has to do something about it."""
    return _acts_for(world, ask.sender, hears)


def _acts_for(world: World, sender: Address, hears: Hears) -> bool:
    """A lead is woken by its own machine, and all else is up to that of the thread."""
    if hears.how in (who_hears.STEP, who_hears.LATER):
        return False
    by = hears.whom if hears.how == who_hears.WAKE and hears.whom else sender
    return world.now(by)[0] == world.here


def _still_holds(world: World) -> None:
    """What a thread has said stays. What was only seen of one here holds no longer once it goes on or is settled."""
    still = {desk.STOPPED: ("failed",), desk.LIMIT: ("failed",), desk.RESTS: desk.ENDED}
    world.asks = [
        ask
        for ask in world.asks
        if ask.kind in (*desk.KINDS, desk.WENT)
        or ask.sender[0] != world.here
        or world.states.get(ask.sender) in still[ask.kind]
    ]


def tells(state: Path, now: float) -> None:
    """Wake a lead of this machine that rests, and tell the owner what nobody else can hear. Each of it once. Then see to it
    that somebody looks again when the next thing is due."""
    # In the middle of an update that is left to the look that comes after it. It would start others who have half of each.
    if stays.touched() or not (here := threads.machine()):
        return
    cannot = ""
    try:
        world = desk.world(state, here)
        # First, so that nobody is woken for what goes on by itself.
        goes = _goes_on(state, world, now)
        due = any(_acts(world, *one) and _due(one[0]) <= world.at for one in _unheard(world))  # fmt: skip
        due = due or any(now - line.when >= desk.GRACE_S for line, _ in _ready(world))
        if not due or who_hears.fresh(world):
            _still_holds(world)
            # Also if nothing is due: then nobody is deaf any more, and no phone waits for more.
            cannot = _tells(state, world, now)
        else:
            cannot = "Nobody can be woken from here: T3 can't be read."
        try:
            promised = words.wake(state, world, now)
        except (OSError, ValueError, LookupError, sqlite3.Error, HarnessError) as exc:
            # A busy list must not delay an earlier alarm for something else.
            promised = now + EACH_S
            cannot = (
                cannot or f"Promised times could not be checked ({type(exc).__name__})."
            )
        _blind(state, "look", cannot, now)
        # Whoever has just been told waits for nothing more.
        at = _next(state, desk.world(state, here), now)
        at = min(filter(None, (at, goes, promised)), default=0)
        if cannot:
            at = min(at or now + EACH_S, now + EACH_S)
        if at:
            wakes_at(state, at)
        else:
            # harness: allow-private-unlink The mark in our own private state that nobody waits for any more.
            alarm(state).unlink(missing_ok=True)
    except (OSError, ValueError, LookupError, sqlite3.Error, HarnessError) as exc:
        # The desk says it, if at least that can be written. And somebody tries it again.
        with suppress(OSError, sqlite3.Error, HarnessError):
            _blind(state, "look", f"Nobody can be woken from here right now ({type(exc).__name__}).", now)  # fmt: skip
        with suppress(OSError, HarnessError):
            wakes_at(state, now + EACH_S)


def _goes_on(state: Path, world: World, now: float) -> float:
    """Let those go on whose account is empty. Whatever goes wrong there takes nothing from the others."""
    try:
        at, cannot = goes_on.look(state, world, now), ""
    except goes_on.ODD as exc:
        at, cannot = now + EACH_S, f"Threads whose account is empty can't go on by themselves here right now ({type(exc).__name__})."  # fmt: skip
    _blind(state, "limits", cannot, now)
    # What stays open here costs an account later, and nobody waits for it.
    with suppress(*goes_on.ODD):
        goes_on.closes(state, world, now)
    return at


def _told(state: Path) -> dict[tuple[str, str], float]:
    """What was told to whom, and when. Also since when somebody is deaf, and what went wrong."""
    with migration_view.opened(desk.store(state)) as db:
        ask = "SELECT thread, what, at FROM desk_told WHERE thread = '' OR what IN ('deaf', 'tried:woke')"
        return {(row[0], row[1]): row[2] for row in db.execute(ask)} if db else {}


def _blind(state: Path, slot: str, cannot: str, now: float) -> None:
    """What the desk says of this machine as long as it is so. The look and the phone each say their own."""
    begin = f"blind:{slot}:"
    last = {what for who, what in _told(state) if not who and what.startswith(begin)}
    if last != (new := {f"{begin}{cannot}"} if cannot else set[str]()):
        with desk.writing(state) as db:
            db.executemany("DELETE FROM desk_told WHERE thread = '' AND what = ?", [(x,) for x in last])  # fmt: skip
            db.executemany("INSERT OR REPLACE INTO desk_told VALUES('', ?, ?)", [(x, now) for x in new])  # fmt: skip


def _deaf(state: Path, names: Collection[str], tried: Collection[str], now: float) -> dict[str, float]:  # fmt: skip
    """Since when these can't be reached. Whoever can is no longer among them, and nobody is before it was tried."""
    since = {who: at for (who, what), at in _told(state).items() if what == "deaf"}
    gone, new = since.keys() - {*names}, {*tried} - since.keys()
    if gone or new:
        with desk.writing(state) as db:
            db.executemany("DELETE FROM desk_told WHERE what = 'deaf' AND thread = ?", [(who,) for who in gone])  # fmt: skip
            # Two may look at the same moment.
            db.executemany("INSERT OR IGNORE INTO desk_told VALUES(?, 'deaf', ?)", [(who, now) for who in new])  # fmt: skip
    return dict.fromkeys(new, now) | {who: at for who, at in since.items() if who in names}  # fmt: skip


def _wakes(unheard: Collection[tuple[Ask, Hears]]) -> dict[Address, list[Ask]]:
    """What each lead hears that has to be woken for it."""
    of: dict[Address, list[Ask]] = defaultdict(list)
    for ask, hears in unheard:
        if hears.whom and hears.how == who_hears.WAKE:
            of[hears.whom].append(ask)
    return of


def _tells(state: Path, world: World, now: float) -> str:
    """Returns what could not be done, and nothing if all is well."""
    began = time.monotonic()
    unheard = [one for one in _unheard(world) if _acts(world, *one)]
    due = [one for one in unheard if _due(one[0]) <= world.at]
    of: dict[Address, list[Ask]] = defaultdict(list)
    for lead, asks in _wakes(unheard).items():
        if its := desk.gathered(asks, world.at, _due):
            of[lead] = its
    # Give a reader time to start, and an urgent message carrying the same line time to arrive.
    ready = [
        (line, to) for line, to in _ready(world) if now - line.when >= desk.GRACE_S
    ]
    notes = readings.on_desk(
        state, world, [line for line, _ in ready], now, waking=True
    )
    handins: dict[Address, list[desk.Line]] = defaultdict(list)
    for line, to in ready:
        if not line.tip or line.key in notes:
            handins[to].append(line)
    reached, tried, known = set[Address](), set[Address](), set[str]()
    # harness: allow-loop-io a few leads at most, one message for each, and no more after LONG_S
    for lead in dict.fromkeys([*of, *handins]):
        if time.monotonic() - began > LONG_S:
            break
        asks, units = of[lead], handins[lead]
        tried.add(lead)
        # What a message has brought is known, also if the hooks of this lead do not run.
        said = {ask.id: ask.when for ask in asks if ask.kind in desk.KINDS}
        said.update((line.short, line.when) for line in units)
        named = desk.came(lead[1], said)
        known |= named
        left = [ask for ask in asks if ask.id not in named]
        # All of it in one message, or there would be a second one for the rest.
        lines = desk.together(world, left, now)
        shown = [*dict.fromkeys(lines.values())][: desk.SHOWN]
        lines |= {ask.id: desk.named(ask, now) for ask in left if lines[ask.id] not in shown}  # fmt: skip
        new = [line for line in units if line.short not in named]
        for index, line in enumerate(new):
            text = (
                desk.brief(line, now, notes.get(line.key, ""))
                if index < desk.SHOWN
                else f"{line.unit} ready. See `harness desk`."
            )
            lines[f"ready:{line.short}"] = f"{text} (harness desk, {line.short})"
        if who_hears.wake(state, world, lead, lines, now):
            reached.add(lead)
        else:
            units = [line for line in units if line.short in named]
            asks = [ask for ask in asks if ask.id in named]
        desk.seen(state, lead, units, asks, now)
    # Only what can't wait makes somebody deaf. A hand-in never rings the phone.
    rest = [
        (ask, hears)
        for ask, hears in due
        if hears.whom not in reached
        and ask.id not in known
        and ask.kind in who_hears.RINGS
    ]
    tried |= {hears.whom for _, hears in rest if hears.whom and hears.how == who_hears.UNKNOWN}  # fmt: skip
    names = {hears.whom for _, hears in rest if hears.whom}
    deaf = _deaf(state, {who[1] for who in names}, {who[1] for who in names & tried}, now)  # fmt: skip
    rings = [
        (ask, hears)
        for ask, hears in rest
        for waited in [now - deaf.get(hears.whom[1], now) if hears.whom else None]
        if who_hears.rings(
            world, hears, ask.kind, ask.sender, world.at - ask.when, waited
        )  # fmt: skip
    ]
    return _owner(state, world, rings, now)


def _owner(state: Path, world: World, rings: Collection[tuple[Ask, Hears]], now: float) -> str:  # fmt: skip
    """What nobody else can hear, all of one moment in one line. A stop goes one step up, to whoever gave the thread its work,
    and that is the owner if they began it. So one lead that stops is one message, however many wait for it. It leaves our
    machines, so it names no thread and quotes nobody. Returns why it can't be told."""
    told = _told(state)
    new = {ask.id: (ask, hears) for ask, hears in rings if (OWNER, f"owner:{ask.id}") not in told}  # fmt: skip
    if not new:
        if (OWNER, "ring") in told:
            desk.tell(state, OWNER, [], now, over="ring")
        _blind(state, "phone", "", now)
        return ""
    if not _phone().is_file():
        return "The owner can't be told from here: account-helper is missing."
    if (since := told.get((OWNER, "ring"))) is None:
        with desk.writing(state) as db:
            # Whoever looks at the same moment may have been first.
            db.execute("INSERT OR IGNORE INTO desk_told VALUES(?, 'ring', ?)", (OWNER, now))  # fmt: skip
        return ""
    if now - since < _together(now):
        return ""
    if not (ids := who_hears.claim(state, OWNER, "owner", [*new], now)):
        return ""
    text = _line([new[id_] for id_ in ids], world)
    code = "from harness_core.stopped import tell_owner; tell_owner(*sys.argv[2:])"
    migration_view.away(code, str(state), text, *ids)
    return ""


def _together(now: float) -> int:
    hour = datetime.fromtimestamp(now).hour
    return NIGHT_S if hour >= 23 or hour < 7 else TOGETHER_S


def _line(rings: Collection[tuple[Ask, Hears]], world: World) -> str:
    """For a phone. The machine stands above it already."""

    def many(n: int, one: str, more: str) -> list[str]:
        return [] if not n else [one if n == 1 else f"{n} {more}"]

    mine = [ask for ask, hears in rings if hears.how == who_hears.OWNER]
    stops = {world.now(ask.sender) for ask in mine if ask.kind == desk.STOPPED}
    deaf = {hears.whom for _, hears in rings if hears.whom}
    # Each thread once, and only if it waits now.
    waits = len(
        {
            world.now(ask.sender)
            for ask in world.asks
            if world.open(ask) and world.hears(ask).whom in stops
        }
        - stops
    )
    said = many(len(stops), "A thread has stopped with an error", "threads have stopped with an error")  # fmt: skip
    if said and waits:
        said[0] += f", and {waits} more wait{'s' if waits == 1 else ''} for {'it' if len(stops) == 1 else 'them'}"  # fmt: skip
    asked = len(mine) - sum(ask.kind == desk.STOPPED for ask in mine)
    said += many(asked, "A thread has a question that only you can answer", "threads have questions that only you can answer")  # fmt: skip
    said += many(len(deaf), "A lead that others wait for can't be reached", "leads that others wait for can't be reached")  # fmt: skip
    return ". ".join([*said, "Open T3 to see which."])


# ---- Somebody looks again when it is time -------------------------------------------------------------------------------

EACH_S: Final = 300
"""So often somebody looks as long as a thread works here. One that ends with an error starts no hook."""
OFF: Final = "HARNESS_DESK_ALARM"
"""Set to `off`, nobody sleeps on this machine. For tests, which would leave them behind."""


def look_again(state: Path, key: str, at: float, wait: float = 5) -> None:
    """See to it that somebody on this machine looks again then, for whoever needs it. A new time takes the place of the last
    one under the same key, and 0 takes it away."""
    with desk.writing(state, wait) as db:
        db.execute("DELETE FROM desk_due WHERE key = ?", (key,))
        if at:
            db.execute("INSERT INTO desk_due VALUES(?, ?)", (key, at))
    if at:
        wakes_at(state, at)


def _asked_for(state: Path, now: float) -> list[float]:
    """The times that somebody has asked for. What is due is over with this look."""
    with migration_view.opened(desk.store(state)) as db:
        # A store from before has none yet.
        there = "SELECT 1 FROM sqlite_master WHERE name = 'desk_due'"
        if db is None or not db.execute(there).fetchone():
            return []
        at = [row[0] for row in db.execute("SELECT at FROM desk_due")]
    if any(one <= now for one in at):
        with desk.writing(state) as db:
            db.execute("DELETE FROM desk_due WHERE at <= ?", (now,))
    return at


def _next(state: Path, world: World, now: float) -> float:
    """When the next thing is due that no hook tells of. 0 if there is none. What is due already and still not done is tried
    again after `EACH_S`, so nobody ever sleeps for good over something."""
    at, told = _asked_for(state, now), _told(state)
    here = [how for who, how in world.states.items() if who[0] == world.here]
    # If T3 can't be read here, or who has stopped, nobody knows what is due.
    if (
        world.machines.get(world.here)
        or world.here in world.unseen
        or any(how in desk.WORKS or how == "queued" for how in here)
    ):
        at.append(now + EACH_S)

    def until(when: float) -> float:
        return when if when > now else now + EACH_S

    unheard = _unheard(world)
    for asks in _wakes([one for one in unheard if _acts(world, *one)]).values():
        if (gathers := desk.gathers(asks, now, _due)) > now:
            at.append(gathers)
    for ask, hears in unheard:
        if hears.whom and hears.how == who_hears.LATER:
            # Then whoever is above hears it, on whichever machine.
            at.append(until(max(ask.when, world.last.get(hears.whom, 0)) + who_hears.HOUR_S))  # fmt: skip
        elif hears.how == who_hears.WAKE and _acts(world, ask, hears):
            at.append(until(_due(ask)))
        elif ask.kind not in who_hears.RINGS or (OWNER, f"owner:{ask.id}") in told:
            continue
        elif _acts(world, ask, hears):
            at.append(until(max(_due(ask), ask.when + hears.after)))
        elif hears.whom and world.now(ask.sender)[0] == world.here != hears.whom[0]:
            # The other machine may be switched off before they have read it. A look asks it again, so one that is well is
            # heard before anybody calls it silent.
            heard = world.listed.get(hears.whom[0], now)
            at.append(until(heard + neighbours.SILENT_S - 2 * EACH_S))
    # What went wrong is tried again, and whoever stays deaf is told on.
    for (who, what), when in told.items():
        if what == "deaf":
            at.append(when + who_hears.HOUR_S)
        elif what == "ring" and not who:
            # The night may begin or end meanwhile.
            at.append(when + max(_together(when), _together(now)))
        elif what in ("tried:woke", "tried:owner"):
            at.append(when + who_hears.AGAIN_S)
    for line, _ in _ready(world):
        at.append(until(line.when + desk.GRACE_S))
    for line in world.latest():
        # A report can wait. A writer who stopped on that report may need help.
        sender = world.now(line.sender)
        if (
            not line.ready
            and world.mark(line.key).over < line.at
            and world.states.get(sender) in desk.ENDED
            and (hears := world.hears(line)).how == who_hears.WAKE
            and _acts_for(world, sender, hears)
        ):
            at.append(max(line.when, world.last.get(sender, 0)) + desk.REST_S)
    return min((one for one in at if one > now), default=0)


def alarm(state: Path) -> Path:
    """A file whose time says when somebody looks again. Without it nobody waits for anything."""
    return desk.store(state).parent / "alarm"


def _bed(state: Path) -> Path:
    return desk.store(state).parent / "sleeps.lock"


def nobody_sleeps(state: Path) -> bool:
    try:
        with files.exclusive_lock(_bed(state), timeout_s=0):
            return True
    except HarnessError:
        return False


def wakes_at(state: Path, at: float) -> None:
    """See to it that somebody on this machine looks again then, or sooner if somebody else needs it."""
    note, now = alarm(state), time.time()
    files.ensure_private_dir(note.parent, base=state)
    with suppress(FileNotFoundError):
        if now < (sooner := note.stat().st_mtime) < at:
            at = sooner
    note.touch(mode=0o600)
    os.utime(note, (at, at))
    if os.environ.get(OFF) != "off" and nobody_sleeps(state):
        code = "from harness_core.stopped import sleeps; sleeps(*sys.argv[2:])"
        migration_view.away(code, str(state))


def sleeps(folder: str) -> None:
    """Until the alarm, in a process of its own, and then start a look. There is one on each machine, for some minutes: the look
    sets the next alarm. It ends at once when the alarm is gone."""
    state = Path(folder)
    with suppress(HarnessError, OSError):
        with files.exclusive_lock(_bed(state), timeout_s=0):
            began = time.time()
            while 0 <= time.time() - began < 3 * EACH_S:
                if (left := alarm(state).stat().st_mtime - time.time()) <= 0:
                    break
                time.sleep(min(left, STEP_S))
            if not stays.settles():
                return
        # The place is free before the look begins, because that sets the next alarm and starts whoever sleeps until then.
        desk.spread(state, time.time())
        # Somebody may have set it while this one was still there, and started nobody for that reason.
        if (at := alarm(state).stat().st_mtime) > time.time() and nobody_sleeps(state):
            wakes_at(state, at)
