"""Every reader begins here, by itself: the first one for a hand-in, the same one again after a repair, and another one if it can't.

Whoever hands in leaves here all that a reader needs, and goes on with something else. Beside the looks one program goes over what has
no reader at work. It asks `places` who has room, begins a thread there, and gives it the piece once its turn has really begun. Until
then nobody has it, or the one before keeps it, and if that one answers meanwhile, its verdict counts. The change from one to the other
is a single write into `readings`, so there is never more than one whose word counts.

A reader that is at work is never replaced, however late its text comes: its own machine is asked whether its turn has begun. One
that a person or an agent has stopped isn't replaced either. If its lead has named nobody, none begins: whether it needs one can't be
seen from here, so that lead is asked, once. Whoever hands in and their lead read one line about all of it."""

import json
import re
import shlex
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    catalog,
    desk,
    files,
    goes_on,
    handed,
    kept_messages,
    landing,
    migration_view,
    move_t3,
    neighbours,
    packet,
    paths,
    places,
    reading_order,
    readings,
    stopped,
    t3_runs,
    threads,
    who_hears,
    who_read,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.places import Place
from harness_core.readings import FIX, GO, OPEN, VOID, Known, Piece, Reading, Verdict
from harness_core.threads import Address

UNSENT_S: Final = 90
"""After so long a reader counts as one that doesn't begin, and so does one whose writer still got a call to send, from the version before.
Of 102 that began, 95 had begun by then. The others lose nothing by it, because one verdict counts."""
BEGINS_S: Final = 60
"""So long one that was begun here has for its turn. Then somebody else is asked."""
ALONE_S: Final = 600
"""So long a lead who has named nobody has time to give it to somebody by hand. Half of them had done it after six minutes. Then they are
asked, once. Of 40 such hand-ins 6 were read already, 5 were being read, 3 were layout or a measurement, 20 were parts that their lead
puts together, and 6 needed a reader. Neither their files nor their words tell these apart."""
ASKS: Final = "You have named nobody who reads what is ready."
AGAIN_S: Final = 300
GONE_S: Final = 600
"""After so long without a word from its machine, and without an answer to a question, a reader counts as gone."""
SHORT_S: Final = 5
LOOK_S: Final = 10
STUCK_S: Final = 3600
AT_ONCE: Final = 4
"""So many places are tried in one go."""
KEPT_S: Final = 90 * 86_400
SHORT: Final = 12
"""So much of a commit stands in the list of what was handed in on the desk."""
TAKES_OVER: Final = "From the harness: another reader has taken this reading over."
"""The beginning tells `stopped` that no person has pressed Stop."""

FIRST: Final = "first"
"""It has had no reader yet, or its lead has let it go on, so there is no cause to name."""
HUNG: Final = "hung"
UNNAMED, OWN, EMPTY, UNSENT, NEVER, FAILED, SILENT, GONE, NO_ROOM = "unnamed", "own", "empty", "unsent", "never", "failed", "silent", "gone", "no_room"  # fmt: skip
CAUSES: Final = {
    UNNAMED: "nobody was named to read it",
    HUNG: "its lead has given up the one before, who said nothing",
    OWN: "the reader that was named is of the provider that has written it",
    EMPTY: "the account of its reader was empty",
    UNSENT: "its reader was never started",
    NEVER: "its reader didn't begin",
    FAILED: "its reader ended with an error",
    SILENT: "its reader ended without a verdict",
    GONE: "the machine of its reader was gone",
    NO_ROOM: "no reader had room",
}


class Hand(NamedTuple):
    """One hand-in of this machine. `next` is the reader that is about to begin, and `ends` those that are to be told that it is over."""

    thread: str
    tip: str
    unit: str
    lead: Address
    at: float
    about: Row
    began: float
    over: float
    due: float
    next: Row
    avoid: list[list[Any]]
    ends: list[list[str]]
    causes: list[str]
    why: str


def _hand(row: Sequence[Any]) -> Hand:
    thread, tip, unit, lead, at, about, began, over, due, next_, avoid, ends, causes, why = row  # fmt: skip
    return Hand(
        *(thread, tip, unit, neighbours.address(lead), at, json.loads(about), began, over, due),
        *(json.loads(next_) if next_ else {}, json.loads(avoid), json.loads(ends), json.loads(causes), why),
    )  # fmt: skip


_COLUMNS: Final = "thread, tip, unit, lead, at, about, began, over, due, next, avoid, ends, causes, why"  # fmt: skip


def _hands(state: Path, where: str, *more: object) -> list[Hand]:
    """A store that an older harness has made gets this table with the next write."""
    with migration_view.opened(readings.store(state)) as db:
        if not db or not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'reading_hands'").fetchone():  # fmt: skip
            return []
        ask = f"SELECT {_COLUMNS} FROM reading_hands WHERE {where}"
        return [_hand(row) for row in db.execute(ask, more)]


def previous_hand(state: Path, thread: str, before: float) -> float:
    previous = _hands(state, "thread = ? AND at < ? ORDER BY at DESC LIMIT 1", thread, before)  # fmt: skip
    return previous[0].at if previous else 0.0


def _notes(state: Path, hand: Hand, **new: object) -> Hand:
    """Keep something new of a hand-in, and return it as it is then."""
    raw = {key: json.dumps(value) if key in ("next", "avoid", "ends", "causes", "about") else value for key, value in new.items()}  # fmt: skip
    if new.get("next") == {}:
        raw["next"] = ""
    with readings.writing(state) as db:
        db.execute(
            f"UPDATE reading_hands SET {', '.join(f'{key} = ?' for key in raw)} WHERE thread = ? AND tip = ?",
            (*raw.values(), hand.thread, hand.tip),
        )
    return hand._replace(**cast(dict[str, Any], new))


def keeps(state: Path, mine: Address, lead: Address, unit: str, piece: Piece, by: tuple[str, str], wrote: readings.Writers, may: Sequence[Sequence[object]], now: float, ticket: str = "", merged: Collection[str] = ()) -> Hand:  # fmt: skip
    """All that a reader of this hand-in needs, so that one can begin without its writer. `wrote` are the providers that have surely
    written it, none if nobody can say that, and those that perhaps have. `may` is what the review policy of its repository says of
    each model."""
    about = {
        "said": now,
        "merged": sorted(merged),
        "piece": {**piece._asdict(), "folder": str(piece.folder), "older": sorted(piece.older)},
        "helped": wrote.helped, "unknown": wrote.unknown,
        **{"by": [*by], "wrote": sorted(wrote.wrote), "perhaps": sorted(wrote.perhaps), "may": [*map(list, may)]},
        "project": threads.about(mine[1])[0],
        "ticket": ticket,
    }  # fmt: skip
    with readings.writing(state) as db:
        db.execute(
            """UPDATE reading_hands SET over = ? WHERE thread = ? AND unit = ? AND tip <> ? AND over = 0
                AND NOT EXISTS (SELECT 1 FROM readings r WHERE r.tip = reading_hands.tip AND r.thread = reading_hands.thread AND r.state = 'open' AND r.began > 0)""",
            (now, mine[1], unit, piece.tip),
        )
        db.execute(
            """INSERT INTO reading_hands(thread, tip, unit, lead, at, about) VALUES(?, ?, ?, ?, ?, ?)
               ON CONFLICT(thread, tip) DO UPDATE SET unit = excluded.unit, lead = excluded.lead,
                 about = json_set(excluded.about, '$.order', reading_hands.about -> '$.order'), over = 0, due = 0""",
            (mine[1], piece.tip, unit, "\t".join(lead), now, json.dumps(about)),
        )
        db.execute("DELETE FROM reading_hands WHERE at < ?", (now - KEPT_S,))
    return _hands(state, "thread = ? AND tip = ?", mine[1], piece.tip)[0]


def _piece(hand: Hand) -> Piece:
    its: Row = {**hand.about["piece"]}
    its |= {"folder": Path(its["folder"]), "older": frozenset(its["older"])}
    its["around"] = tuple((what, tuple(names)) for what, names in its["around"])
    return Piece(**its)


def allows(may: Iterable[Sequence[Any]], target: Row) -> bool:
    """Whether the review policy of the repository lets this one read it. Of two entries that fit the stricter one counts."""
    by, line = target["providerInstanceId"], catalog.model_line(target["model"])
    its = [ok for who, model, its_line, ok in may if who == by and (model == target["model"] or its_line in ("default", line))]  # fmt: skip
    return bool(its) and all(its)


def author(hand: Hand) -> tuple[str, str] | None:
    """The turn that handed it in may have done only that."""
    by, model = hand.about["by"]
    return (by, model) if not hand.about["wrote"] or hand.about.get("unknown") or by in hand.about["wrote"] else None  # fmt: skip


def nobody_may(hand: Hand) -> bool:
    """Whether this repository lets nobody read these files but the provider of the writer."""
    return not any(ok and (who != hand.about["by"][0] or not author(hand)) for who, _, _, ok in hand.about["may"])  # fmt: skip


_UNSURE: Final = "nobody can say for sure who has written it"


def needs_name(why: str) -> bool:
    """Only an explicit choice can resolve unknown authorship. A provider exclusion inside a retry notice concerns only that provider."""
    return why.startswith(_UNSURE)


def _choices(hand: Hand) -> tuple[set[str], bool]:
    wrote = set(hand.about["wrote"])
    allowed = {who for who, _, _, ok in hand.about["may"] if ok} - (wrote or {hand.about["by"][0]})  # fmt: skip
    unknown = not wrote or bool(hand.about.get("unknown"))
    return allowed, unknown or bool(allowed) and allowed.issubset(hand.about["perhaps"])


def unsure(hand: Hand, target: Row) -> str:
    by, model = hand.about["by"]
    allowed, restricted = _choices(hand)
    if not restricted:
        return ""
    if target.get("providerInstanceId") not in allowed:
        return f"{_UNSURE}, so only a reader that its lead names may read it: `harness desk plan --reader TARGET --unit {shlex.quote(hand.unit)}`"  # fmt: skip
    if hand.about["wrote"] and not hand.about.get("unknown"):
        return ""
    named = readings.another(by, model, target)
    return named and f"{_UNSURE}, and {named}. Its lead can name another one: `harness desk plan --reader TARGET`"  # fmt: skip


def asks(config: paths.HarnessPaths, its: Known, hand: Hand, now: float) -> Callable[[Row, set[str]], Place]:  # fmt: skip
    """The one question who has room for a reader of this hand-in, as `readings.chosen` puts it."""
    wrote, by = {*hand.about["wrote"]}, hand.about["by"][0]
    plan = its.plan(its.world.now(hand.lead), hand.unit)
    led = plan.target if plan else {}
    named = str(led.get("providerInstanceId", ""))
    unknown = not wrote or hand.about.get("unknown", False)
    avoid = readings.empty(its, now)
    avoid |= {(machine, who): until for machine, who, until, _ in hand.avoid if until > now}  # fmt: skip

    def place(prefer: Row, barred: set[str]) -> Place:
        """Whom the lead has named may read also if a commit that nobody has signed could be theirs, but never if one surely is.
        `places` was told whom to leave out, and says neither why nor until when, so both are said here."""

        def may(target: Row) -> bool:
            """If nobody can say for sure who has written it, only whom the lead has named may read it."""
            matches = all(target.get(key) == led.get(key) for key in ("providerInstanceId", "model"))  # fmt: skip
            return (not unknown or matches) and allows(hand.about["may"], target)

        repo: str = hand.about["piece"]["repo"]
        no = (wrote or {by}) | {*hand.about["perhaps"]} - {named} | barred
        got = places.reader(config, repo, prefer=prefer, wrote=no, may=may, avoid=avoid.keys(), now=now, project=hand.about["project"])  # fmt: skip
        if got.machine:
            return got
        allowed, restricted = _choices(hand)
        only = (named if named in allowed - barred else "") if restricted else None
        read = (allowed & {named} if restricted else allowed) - no
        ends_ = [until for (_, who), until in avoid.items() if until and who in read]
        return replace(
            got,
            until=min([*ends_, *([got.until] if got.until else [])], default=0.0),
            why=". ".join([*_left_out(hand, no, barred, avoid, only), got.why]),
        )

    return place


def _left_out(hand: Hand, no: set[str], barred: set[str], avoid: Mapping[tuple[str, str], float], named: str | None) -> list[str]:  # fmt: skip
    """Whom nobody has asked, and why. Otherwise it looks as if they had no room either, and a lead looks for it in the wrong place."""
    about = hand.about
    helped: Row = about.get("helped", {})
    whys: list[str] = []
    if named is not None:
        only = f"the named provider {named}" if named else "a reader its lead names"
        whys.append(f"{_UNSURE}, so only {only} may read it. Its lead can choose with `harness desk plan --reader TARGET --unit {shlex.quote(hand.unit)}`")  # fmt: skip
    for who in sorted({who for who, _, _, ok in about["may"] if ok} - {about["by"][0]}):
        if who in about["wrote"]:
            how = f'has worked in a helper of its writer, "{threads.one_line(helped[who], 60)}"' if who in helped else "has written a part of it"  # fmt: skip
        elif who in barred:
            how = "has failed at this commit, or its own filter has stopped it there, so only its lead can name it for that"  # fmt: skip
        elif who in no:
            how = "may have written a commit without a name under it, so only its lead can name it"  # fmt: skip
        elif named is not None and who != named:
            how = "was not asked because its lead did not name it"
        elif ends_ := [until for (_, name), until in avoid.items() if name == who]:
            known_ = [until for until in ends_ if until]
            how = f"had an empty account or didn't begin{f', until {readings.clock(min(known_))}' if known_ else ''}"  # fmt: skip
        else:
            continue
        whys.append(f"{who} {how}")
    return whys


def silent(state: Path, lead: Address, here: str, now: float) -> str:
    """A stop of a lead whose machine nobody hears would be missed. So it doesn't count as "not stopped"."""
    if lead[0] == here or lead == desk.NOBODY:
        return ""
    heard = _heard(state).get(lead[0])
    if heard and now - heard < neighbours.SILENT_S:
        return ""
    long = f"for {neighbours.since(now - heard)}" if heard else "yet"
    return f"Nobody here has heard from your lead's machine {long}, so nobody knows whether it was stopped. No reader begins until it is heard."  # fmt: skip


def _heard(state: Path) -> dict[str, float]:
    with neighbours.opened(state) as db:
        return dict(db.execute("SELECT id, heard FROM machines")) if db else {}


_RUNS: Final = "orchestration_v2_projection_runs"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_SHAPE: Final[dict[str, Mapping[str, str]]] = {
    _RUNS: dict.fromkeys(("run_id", "thread_id", "status", "payload_json"), "TEXT") | {"ordinal": "INTEGER"},
    _MESSAGES: dict.fromkeys(("message_id", "thread_id", "role", "created_at", "payload_json"), "TEXT"),
    _ITEMS: dict.fromkeys(("thread_id", "run_id", "type", "payload_json"), "TEXT"),
}  # fmt: skip
_BY: Final = {
    _RUNS + "_thread_ordinal_idx": ("thread_id", "ordinal"),
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
    _ITEMS + "_thread_type_idx": ("thread_id", "type", "status"),
}
_TURNS: Final = f"""
    SELECT r.status, json_extract(r.payload_json, '$.startedAt', '$.completedAt'),
           CASE WHEN coalesce(json_extract(r.payload_json, '$.usageLimitContinuationOfRunId'),
                              json_extract(r.payload_json, '$.restartContinuationOfRunId')) IS NULL
                THEN instr(coalesce(json_extract(m.payload_json, '$.text'), ''), ?2) BETWEEN 1 AND ?3 END
      FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
      LEFT JOIN {_MESSAGES} m ON m.message_id = json_extract(r.payload_json, '$.userMessageId')
     WHERE r.thread_id = ?1 ORDER BY r.ordinal DESC LIMIT 20
"""
"""The newest first, and if this order began it. One that T3 began itself belongs to the order before."""
_ANSWER: Final = f"""
    SELECT json_extract(m.payload_json, '$.text') FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE m.thread_id = ? AND m.role = 'assistant' ORDER BY m.created_at DESC LIMIT 1
"""


_WHY: Final = f"""
    SELECT i.type, json_extract(i.payload_json, '$.failure.message') FROM {_ITEMS} i INDEXED BY {_ITEMS}_thread_type_idx
     WHERE i.thread_id = ?1 AND i.type IN ('run_interrupt_request', 'error')
       AND i.run_id = (SELECT r.run_id FROM {_RUNS} r INDEXED BY {_RUNS}_thread_ordinal_idx
                        WHERE r.thread_id = ?1 ORDER BY r.ordinal DESC LIMIT 1)
"""
"""Whether somebody has stopped its last turn, and with which error that ended. No answer says it."""


def begins(state: Path, said: Row) -> Row:
    """Begin a reader here, if there is still room, or give the next commit to one that has read a part of the piece. The same order comes
    again if its answer was lost, and begins no second one. T3 only says that a person has begun it, so its lead is written down
    here."""
    new, lead, goes_on_ = (
        move_t3.New(**said["new"]),
        said["lead"],
        bool(said.get("goes_on")),
    )
    if not new.thread.startswith(readings.OURS):
        raise handed.No("reader_no_reader", "That is no thread of a reader.")
    config, now = paths.resolve(), time.time()
    turns = _turns(new.thread, str(said.get("mark", "")))
    if any(turn[2] for turn in turns) if goes_on_ else turns:
        return {"ok": True, "how": "there", "why": ""}
    if why := places.still(config, said["target"], now, reservation=said["reservation"]):  # fmt: skip
        return {"ok": True, "how": "refused", "why": threads.one_line(why, 200)}
    with desk.writing(state) as db:
        db.execute("INSERT OR IGNORE INTO desk_led(thread, lead, at) VALUES(?, ?, ?)", (new.thread, "\t".join(lead), now))  # fmt: skip
    try:
        if goes_on_:
            move_t3.says(new.thread, new.order, new.text, new.model, packet.along(new.thread))  # fmt: skip
            return {"ok": True, "how": "begun", "why": ""}
        first = move_t3.launch(new)
    except move_t3.Refused as no:
        places.release(config, said["reservation"])
        return {"ok": True, "how": "refused", "why": threads.one_line(no.args[-1], 200)}
    except (move_t3.Changed, move_t3.Lost, OSError, LookupError) as exc:
        return {"ok": True, "how": "later", "why": threads.one_line(exc, 200)}
    return {"ok": True, "how": "begun" if first else "there", "why": ""}


def _turns(thread: str, mark: str) -> list[tuple[str, str, bool]]:
    """The newest first. An order for one of ours begins with its mark. Further down it is a finding that quotes an earlier one."""
    first = 1 if thread.startswith(readings.OURS) else sys.maxsize
    with t3_runs.table_reader(_SHAPE, _BY, functions=("json_extract", "instr", "coalesce")) as db:  # fmt: skip
        rows = db.execute(_TURNS, (thread, mark, first)).fetchall()
    found, mine = list[tuple[str, str, bool]](), False
    for status, times, begun in reversed(rows):
        mine = mine if begun is None else bool(begun)
        found.insert(0, (status, times, mine))
    return found


def stands(state: Path, said: Row) -> Row:
    """How each of these readers of this machine stands with its order: `[thread, mark]`. One of which T3 knows nothing is
    missing. Whoever has a word with one of ours says it about this reading. One that others use too has other orders after this
    one."""
    found: Row = {}
    for thread, mark in said["readers"]:
        turns = _turns(str(thread), str(mark))
        at = next((n for n, turn in enumerate(turns) if turn[2]), None)
        if at is None:
            continue
        status, times, _ = turns[0] if thread.startswith(readings.OURS) else turns[at]
        began, ended = json.loads(times)
        its: Row = {"status": status, "began": readings.seconds(began), "ended": readings.seconds(ended)}  # fmt: skip
        if thread.startswith(readings.OURS) and status in t3_runs.FINISHED:
            its |= _end(thread, status)
        found[thread] = its
    return {"ok": True, "readers": found}


def _end(thread: str, status: str) -> Row:
    with t3_runs.table_reader(_SHAPE, _BY, functions=("json_extract",)) as db:
        row = db.execute(_ANSWER, (thread,)).fetchone()
        whys = dict(db.execute(_WHY, (thread,)).fetchall())
    ran = [[one.instance, one.model] if one else None for one in t3_runs.models_since(thread, 0)]  # fmt: skip
    until = t3_runs.full_until(thread) if status == "failed" else None
    answer = whys.get("error") if status == "failed" else row[0] if row else ""
    stopped_ = status == "interrupted" and "run_interrupt_request" in whys
    return {
        "answer": str(answer or ""),
        "ran": ran,
        "until": until,
        "stopped": stopped_,
    }


def ends(state: Path, said: Row) -> Row:
    """Tell a reader here that it is over, if it is still at this very order, and close one of ours. It stays there to be read.
    Only this very order counts, because a reader of others may be at something else by now, and after a repair one of ours has
    a newer order. `goes_on.closes` closes one whose account is empty, but it doesn't know one of ours that has never got the
    piece, and T3 would let that go on later."""
    thread, mark = str(said["thread"]), str(said["mark"])
    ours, turns = thread.startswith(readings.OURS), _turns(thread, mark)
    waits_ = ours and t3_runs.full_until(thread) is not None
    if turns and turns[0][2] and (turns[0][0] not in t3_runs.FINISHED or waits_):
        move_t3.stop(thread, TAKES_OVER)
    if ours and turns and (turns[0][2] or (turns[0][0] in t3_runs.FINISHED and not waits_)):  # fmt: skip
        move_t3.t3("thread", "settle", thread, seconds=who_hears.ANSWER_S)
    return {"ok": True}


def waits(state: Path, now: float) -> float:
    """When the next hand-in is due. Infinite if none waits for anything."""
    with migration_view.opened(readings.store(state)) as db:
        if not db or not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'reading_hands'").fetchone():  # fmt: skip
            return float("inf")
        ask = "SELECT min(due) FROM reading_hands WHERE over = 0 OR next <> '' OR ends <> '[]'"
        due = db.execute(ask).fetchone()[0]
    return float("inf") if due is None else float(due)


class Beside:
    """Goes over the hand-ins beside the looks, so that none of them waits for a machine that is away."""

    def __init__(self, config: paths.HarnessPaths) -> None:
        self.config = config
        self.pool = ThreadPoolExecutor(1)
        self.now: Future[None] | None = None
        self.next = 0.0

    def goes(self) -> None:
        if time.monotonic() < self.next or self.busy():
            return
        self.next = time.monotonic() + LOOK_S
        if waits(self.config.state, time.time()) <= time.time():
            self.now = self.pool.submit(look, self.config)

    def busy(self) -> bool:
        return bool(self.now and not self.now.done())

    def open(self) -> bool:
        """Whether the look has to stay for this. What is due later sets an alarm."""
        return self.busy() or waits(self.config.state, time.time()) < time.time() + 60

    def ends(self) -> None:
        self.pool.shutdown()


def look(config: paths.HarnessPaths, now: float | None = None) -> None:
    """Take every hand-in of this machine as far as it gets now. When the listener begins anew, the last look of the one before
    can still wait for another machine. Two at once would each take what the other has just done for the work of somebody else,
    so the second one leaves it: the next look is due in a moment."""
    state, here = config.state, threads.machine()
    now = time.time() if now is None else now
    if not here:
        return
    with suppress(*readings.broken()), files.exclusive_lock(readings.store(state).with_name("looks.lock"), timeout_s=0):  # fmt: skip
        _Go(config, here, now).all()
    due = waits(state, now)
    if now + 60 <= due < float("inf"):
        stopped.wakes_at(state, due)


@dataclass
class _Go:
    config: paths.HarnessPaths
    here: str
    now: float
    its: Known = field(init=False)
    asked: dict[Address, Row] = field(default_factory=dict[Address, Row])
    mute: set[str] = field(default_factory=set[str])
    """The machines that didn't answer just now."""
    leads: set[Address] = field(default_factory=set[Address])
    """The leads that were asked just now."""

    def __post_init__(self) -> None:
        self.state = self.config.state

    def all(self) -> None:
        """With each also the other commits of its piece, and whoever else has handed in the same commit: what the reader of one
        has just said decides about the others."""
        open_ = "(over = 0 OR next <> '' OR ends <> '[]')"
        due = f"FROM reading_hands WHERE {open_} AND due <= ?"
        hands = _hands(self.state, f"{open_} AND ((thread, unit) IN (SELECT thread, unit {due}) OR tip IN (SELECT tip {due}))", self.now, self.now)  # fmt: skip
        if not hands:
            return
        self.names = kept_messages.places(self.state)
        before = self.shown(hands)
        self.reads(hands)
        self.asks_all(hands)
        if self.settles(hands):
            self.reads(hands)
        self.wakes(hands)
        for hand in hands:
            try:
                self.one(hand)
            except readings.broken() as exc:
                said = getattr(exc, "said", "") or getattr(exc, "code", "") or type(exc).__name__  # fmt: skip
                _notes(self.state, hand, due=self.now + 60, why=f"no reader could begin just now ({threads.one_line(said, 120)}), and it is tried again in a minute")  # fmt: skip
        if self.shown(hands) != before:
            desk.spread(self.state, self.now)

    def shown(self, hands: Collection[Hand]) -> list[Any]:
        """What the lead and the other machines see of them. As long as it is the same, nobody is told anything."""
        tips = (json.dumps([one.tip for one in hands]),)
        with migration_view.opened(readings.store(self.state)) as db:
            if not db:
                return []
            mine = "SELECT thread, tip, why, over > 0 FROM reading_hands WHERE tip IN (SELECT value FROM json_each(?)) ORDER BY thread, tip"
            theirs = "SELECT id, state, began > 0, why FROM readings WHERE tip IN (SELECT value FROM json_each(?)) ORDER BY id"
            return [*db.execute(mine, tips), *db.execute(theirs, tips)]

    def reads(self, hands: Collection[Hand]) -> None:
        world = desk.world(self.state, self.here)
        self.its = readings.known(self.state, world, self.now, {one.tip for one in hands})  # fmt: skip

    def there(self, machine: str, ask: Row) -> Row:
        place = "" if machine == self.here else self.names.get(machine)
        if place is None:
            raise handed.No("reader_no_way", "There is no way from here to that machine.")  # fmt: skip
        return handed.there(self.config, place, ask)

    def asks_all(self, hands: Collection[Hand]) -> None:
        """Ask each machine once for all its readers that somebody here waits for."""
        want: defaultdict[str, dict[str, str]] = defaultdict(dict)
        for hand in hands:
            if hand.next.get("begun"):
                want[hand.next["place"]["machine"]][hand.next["new"]["thread"]] = readings.mark(hand.next["id"])  # fmt: skip
            for one in (self.its.of(hand.tip), self.own(hand)):
                if one and _still(one) and one.began and one.reader[1]:
                    want[one.reader[0]][one.reader[1]] = readings.mark(one.id)
        for machine, its in want.items():
            try:
                said = self.there(machine, {"do": "reader-stands", "readers": [*its.items()]})  # fmt: skip
                self.asked |= {(machine, thread): row for thread, row in said["readers"].items()}  # fmt: skip
            except readings.broken():
                self.mute.add(machine)

    def settles(self, hands: Collection[Hand]) -> bool:
        """Write down what came of the readers that were begun from here. T3 tells their writer nothing of them. One that its
        lead has given up because it hung, and that has said nothing, is left as it is."""
        ended: list[tuple[Any, ...]] = []
        for hand in hands:
            one = self.own(hand)
            if not one or not _still(one) or not one.reader[1].startswith(readings.OURS):  # fmt: skip
                continue
            stand = self.asked.get(one.reader)
            if stand and (said := _judged(stand, one, hand)) and said.why != (one.why if one.state == VOID else None):  # fmt: skip
                if one.why == readings.GIVEN_UP and said.state == VOID:
                    continue
                ran = [x for x in stand["ran"] if x]
                model = "/".join(ran[-1]) if ran else one.model
                ended.append((said.state, self.now, model, json.dumps(said.found), said.why, said.until, one.id))  # fmt: skip
        if not ended:
            return False
        with readings.writing(self.state) as db:
            changed = db.executemany(
                f"""UPDATE readings SET told = CASE WHEN state = 'void' THEN 0 ELSE told END,
                           state = ?, ended = ?, model = ?, found = ?, why = ?, until = ? WHERE id = ? AND {readings.STILL}""",
                ended,
            ).rowcount
        if not changed:
            return False
        for thread in {hand.thread for hand in hands}:
            readings.look(self.state, (self.here, thread), self.now, spreads=False)
        return True

    def wakes(self, hands: Collection[Hand]) -> None:
        """A writer who rests is woken for the verdict of a reader that T3 doesn't know as theirs. One who works reads it between two
        steps. What can't be said now lies on the desk, and is tried again until they have it. If they have moved, the machine
        where they are now brings it to them."""
        with migration_view.opened(readings.store(self.state)) as db:
            ask = "SELECT id FROM readings WHERE told = 1 AND state IN ('go', 'fix') AND tip IN (SELECT value FROM json_each(?))"
            open_ = {row[0] for row in db.execute(ask, (json.dumps([one.tip for one in hands]),))} if db else set[str]()  # fmt: skip
        heard_: list[str] = []
        for one in [one for one in self.its.readings if one.id in open_ and one.reader[1].startswith(readings.OURS)]:  # fmt: skip
            to, text = self.its.world.now(one.writer), readings.heard(self.its, one)
            if to[0] != self.here:
                heard_.append(one.id)
                continue
            again = one.state == FIX and one.round < readings.ROUNDS
            hand = next((hand for hand in hands if again and (hand.thread, hand.tip) == (to[1], one.tip)), None)  # fmt: skip
            anew = partial(packet.along, to[1], hand.about.get("said", hand.at), hand.about["piece"].get("file", "")) if hand else None  # fmt: skip
            if self.tells(to, one, text, anew):
                heard_.append(one.id)
        if heard_:
            with readings.writing(self.state) as db:
                ask = "UPDATE readings SET told = 2 WHERE id IN (SELECT value FROM json_each(?))"
                db.execute(ask, (json.dumps(heard_),))

    def tells(self, whom: Address, one: Reading, text: str, anew: Callable[[], str] | None = None) -> bool:  # fmt: skip
        """Wake a writer who rests for what came of their reading. T3 puts a helper to rest, and each thread that was begun from another
        machine, as soon as its turn ends. Its reader is something it still has out, so it hears that all the same."""
        self.its.world.alive[whom] = time.time()
        return bool(who_hears.wake(self.state, self.its.world, whom, {f"reading:{one.id}": text}, self.now, returning=True, anew=anew))  # fmt: skip

    def own(self, hand: Hand) -> Reading | None:
        """The reading that was begun for this very hand-in: for the same thread on this machine. Only that one is judged, stopped, closed
        and replaced here. Of somebody else's reading of the same commit a hand-in takes the verdict, or waits for it."""
        return self.its.of(hand.tip, (self.here, hand.thread))

    def covered(self, hand: Hand) -> bool:
        about = hand.about
        later = sorted(r.id for tip in about["piece"]["older"] if (r := self.its.of(tip)) and r.state == GO and r.ended >= about.get("said", hand.at))  # fmt: skip
        if not later or later == about.get("checked") or not (piece := _piece(hand)).folder.is_dir():  # fmt: skip
            return False
        if not landing.to_read(self.state, self.its, piece)[0]:
            return True
        _notes(self.state, hand, about={**about, "checked": later})
        return False

    def one(self, hand: Hand) -> None:
        """A writer can change leads while this hand-in waits, so it goes by the same lead as the desk and the reading.
        Nobody else hears how one of ours ends, so it is watched until then, also if its lead has dealt with the piece
        meanwhile. If its lead has given it up and the reader of somebody else is at the same commit, none begins in its
        place who would end that one. As long as nobody knows for sure whether it is still wanted, whoever was asked is
        neither begun nor given the piece."""
        lead = who_hears.brought(
            self.its.world,
            (self.here, hand.thread),
            hand.lead,
            hand.at,
            unit=hand.unit,
            tip=hand.tip,
        )
        hand = hand._replace(lead=lead)
        hand = self.tells_ends(self.for_a_unit(hand))
        one, own = self.its.of(hand.tip), self.own(hand)
        if own and own.state == OPEN and own.began and own.reader[1].startswith(readings.OURS):  # fmt: skip
            if word := self.ends_it(hand):
                self.halts(hand, own, word)
                return
            code, _, due = self.at_work(own)
            if not code:
                self.rests(hand, "", due)
                return
            if one is not own or not self.still(hand):
                self.halts(hand, own, readings.NEEDLESS)
                return
        if own and own.why == readings.GIVEN_UP and not own.ended and one and one is not own and one.began:  # fmt: skip
            hand = self.gives_up(hand, own)
        theirs = one if one is not own and not hand.over and self.still(hand) else None
        if theirs and theirs.state in (GO, FIX) and not self.shares(hand, theirs):
            self.rests(hand, "", self.now + 30)
            return
        if (one and one.state in (GO, FIX)) or hand.over or not self.still(hand) or not one and self.covered(hand):  # fmt: skip
            self.over(hand, own)
            return
        if hand.next and (why := self.unwanted(hand)) is not None:
            if why:
                self.rests(hand, why, self.now + 30)
                return
            hand = self.drops(hand)
        for _ in range(AT_ONCE):
            if hand.next:
                hand, again = self.begins(hand)
                if not again:
                    return
            code, why, due = self.needs(hand)
            if not code:
                self.rests(hand, why, due)
                return
            taken = self.takes(hand, code)
            if not taken.next:
                return
            hand = taken
        _notes(self.state, hand, due=self.now + SHORT_S)

    def shares(self, hand: Hand, one: Reading) -> bool:
        """Tell this writer whose reading it was that counts for them too, once they rest. True if they have it, or have moved."""
        to = self.its.world.now((self.here, hand.thread))
        said = readings.shared(self.its, one, to)
        if not said or to[0] != self.here or self.now - one.began > 86_400:
            return True
        return self.tells(to, one, f"{hand.unit}: {said}")

    def drops(self, hand: Hand) -> Hand:
        """Whoever was about to begin doesn't, and is told so."""
        self.lets_go(hand)
        return self.tells_ends(_notes(self.state, hand, next={}, ends=[*hand.ends, _its(hand.next)]))  # fmt: skip

    def word(self, lead: Address, unit: str) -> str:
        """Why no reader reads this unit any more, by a word of its lead: it is stopped, nobody has to read it, or the reader of another
        unit does. Empty if none of it was said."""
        lead = self.its.world.now(lead)
        if self.its.stopped(lead, unit):
            return readings.STOPPED
        plan = self.its.plan(lead, unit)
        return readings.NEEDLESS if plan and (plan.joined or not plan.target) else ""

    def ends_it(self, hand: Hand) -> str:
        """The word of its lead that ends the reader of this hand-in. If somebody else has handed in the same commit and still needs it
        read, only a stop does: the reader is at that commit already, and what it says counts for them too."""
        word = self.word(hand.lead, hand.unit)
        others = (x for x in self.its.world.lines if x.sender != (self.here, hand.thread) and self.ready(x, hand.tip))  # fmt: skip
        return "" if word == readings.NEEDLESS and any(not self.word(x.lead, x.unit) for x in others) else word  # fmt: skip

    def for_a_unit(self, hand: Hand) -> Hand:
        """One thread can hand in the same commit for two units, and has one reader for it. What its lead says of one of them doesn't count
        for the other. So the hand-in is for one that needs a reader, as long as there is one."""
        mine = (x for x in self.its.world.lines if x.sender == (self.here, hand.thread))
        lie = [line.unit for line in mine if self.ready(line, hand.tip)]
        wants = [unit for unit in lie if not self.word(hand.lead, unit)]
        among = wants or lie or [hand.unit]
        return hand if hand.unit in among else _notes(self.state, hand, unit=among[0])

    def unwanted(self, hand: Hand) -> str | None:
        """Whether no reader may begin with this now. Why, if nobody knows it for sure, and empty if somebody has said so."""
        lead = self.its.world.now(hand.lead)
        if self.word(hand.lead, hand.unit):
            return ""
        if self.its.world.trouble or silent(self.state, lead, self.here, self.now):
            return "no reader begins, because nobody knows right now whether it was stopped"
        return None

    def still(self, hand: Hand) -> bool:
        """Whether this commit still lies on the desk as ready. Its lead may have taken it, and it may be live."""
        its = (x for x in self.its.world.lines if x.sender == (self.here, hand.thread) and x.unit == hand.unit)  # fmt: skip
        return any(self.ready(line, hand.tip) for line in its)

    def ready(self, line: desk.Line, tip: str) -> bool:
        return bool(line.ready and line.tip == tip and self.its.world.mark(line.key).over < line.at)  # fmt: skip

    def over(self, hand: Hand, own: Reading | None) -> None:
        """Nobody has to begin any more. Whoever was about to, and our own reader that has finished, is closed. If its writer
        still has to hear it, the reader stays until then."""
        self.closes(hand)
        gone = [*hand.ends]
        if hand.next:
            self.lets_go(hand)
            gone.append(_its(hand.next))
        if own and own.reader[1].startswith(readings.OURS):
            if own.state in (GO, FIX) and not self.told(own):
                _notes(self.state, hand, next={}, ends=gone, due=self.now + 30, why="")  # fmt: skip
                return
            its = [*own.reader, readings.mark(own.id)]
            gone += [] if its in gone else [its]
        one = self.its.of(hand.tip)
        began = one.began if one and one.state != VOID else hand.began
        hand = _notes(self.state, hand, over=hand.over or self.now, began=began, next={}, ends=gone, why="")  # fmt: skip
        self.tells_ends(hand)

    def halts(self, hand: Hand, one: Reading, why: str) -> None:
        """End one of ours, and nobody begins in its place."""
        with readings.writing(self.state) as db:
            ask = "UPDATE readings SET state = 'void', why = ?, ended = ?, told = 0 WHERE id = ? AND state = 'open'"
            db.execute(ask, (why, self.now, one.id))
        gone = [*hand.ends, [*one.reader, readings.mark(one.id)]]
        self.tells_ends(_notes(self.state, hand, ends=gone, due=self.now + UNSENT_S))

    def gives_up(self, hand: Hand, one: Reading) -> Hand:
        with readings.writing(self.state) as db:
            ask = "UPDATE readings SET state = 'void', why = ?, ended = ?, told = 2 WHERE id = ?"
            db.execute(ask, (readings.GIVEN_UP, self.now, one.id))
        return self.tells_ends(_notes(self.state, hand, ends=[*hand.ends, [*one.reader, readings.mark(one.id)]]))  # fmt: skip

    def told(self, one: Reading) -> bool:
        """Whoever has settled their thread or was stopped reads it on the desk, so after a day it counts as told."""
        with migration_view.opened(readings.store(self.state)) as db:
            row = db.execute("SELECT told FROM readings WHERE id = ?", (one.id,)).fetchone() if db else None  # fmt: skip
        return not row or row[0] == 2 or self.now - one.began > 86_400

    def tells_ends(self, hand: Hand) -> Hand:
        """Tell each reader whose word counts no more. Of a machine that is away it is tried again for a day."""
        left: list[list[str]] = []
        for machine, thread, mark in hand.ends:
            try:
                self.there(machine, {"do": "reader-ends", "thread": thread, "mark": mark})  # fmt: skip
            except (*readings.broken(), move_t3.Changed, move_t3.Refused, move_t3.Lost):
                if self.now - hand.at < 86_400:
                    left.append([machine, thread, mark])
        if left == hand.ends:
            return _notes(self.state, hand, due=self.now + AGAIN_S) if left else hand
        return _notes(self.state, hand, ends=left)

    def needs(self, hand: Hand) -> tuple[str, str, float]:
        """Why another reader has to begin now. Without that, what its lead reads meanwhile, and when to look again."""
        its, now = self.its, self.now
        lead, one = its.world.now(hand.lead), its.of(hand.tip)
        plan = its.plan(lead, hand.unit)
        if plan:
            self.closes(hand)
        if (why := self.unwanted(hand)) is not None:
            needless = self.word(hand.lead, hand.unit) == readings.NEEDLESS
            return "", why, self.late(hand) if needless else self.soon(hand)
        if nobody_may(hand):
            return "", "nobody reads it: the review policy of its repository has no reader of another provider than its writer", now + STUCK_S  # fmt: skip
        if plan and (why := unsure(hand, plan.target)):
            return "", why, self.soon(hand)
        if one and one.state == OPEN:
            late = one.when + UNSENT_S
            if not one.began:
                return (UNSENT, "", 0) if now >= late else ("", "", late)
            return self.at_work(one)
        said = float(hand.about.get("said", hand.at))
        own = self.own(hand)
        if own and not (own.why == readings.STOPPED and own.ended < said):
            return self.ended(own, hand)
        if plan:
            why, ends_ = readings.still_at(its, (self.here, hand.thread), lead, hand.unit, _piece(hand), said)  # fmt: skip
            return ("", why, now + 30 if ends_ else self.soon(hand)) if why else (UNNAMED if UNNAMED in hand.causes else FIRST, "", 0)  # fmt: skip
        if now < (by := hand.at + ALONE_S):
            return "", "", by
        if by_hand := self.by_hand(hand):
            return "", by_hand, now + AGAIN_S
        self.asks_lead(hand, lead)
        return "", "nobody is named to read it, and whether it needs a reader only its lead can say", self.late(hand)  # fmt: skip

    def soon(self, hand: Hand) -> float:
        """When to look again for a word of its lead that lets it go on. Mostly it comes within the hour."""
        return self.now + (30 if self.now - hand.at < STUCK_S else UNSENT_S)

    def late(self, hand: Hand) -> float:
        """When to look again if its lead has wanted no reader for it. They can still name one."""
        return self.now + (AGAIN_S if self.now - hand.at < 86_400 else STUCK_S)

    def asks_lead(self, hand: Hand, lead: Address) -> None:
        """Ask a lead who has named nobody whether what is handed in needs a reader. Once, whatever they answer."""
        if UNNAMED not in hand.causes:
            _notes(self.state, hand, causes=[*hand.causes, UNNAMED])
        world = self.its.world
        before = (x for x in world.asks if x.text.startswith(ASKS) and world.now(x.lead) == lead)  # fmt: skip
        if lead == desk.NOBODY or lead in self.leads or next(before, None):
            return
        self.leads.add(lead)
        text = f'{ASKS} If this one needs a reader: `harness desk plan --reader any --unit "{hand.unit}"`, or without --unit for all of yours. If not: `--nobody`. You are asked this only once.'  # fmt: skip
        desk.say(self.state, (self.here, hand.thread), lead, hand.unit, self.now, directed=False, asks={desk.WORD: (text[: desk.LETTERS], "nobody reads it")})  # fmt: skip

    def closes(self, hand: Hand) -> None:
        """The question has its answer, or nobody needs one any more."""
        mine, world = (self.here, hand.thread), self.its.world
        for x in world.asks:
            if x.sender == mine and x.unit == hand.unit and x.text.startswith(ASKS) and world.open(x):  # fmt: skip
                with suppress(desk.No):
                    desk.close(self.state, world, mine, x.id, self.now)

    def at_work(self, one: Reading) -> tuple[str, str, float]:
        """Told apart: one whose turn has begun is at work, also if nothing has been heard of it for an hour. Its end comes by
        itself: T3 brings it to the writer, and of one of ours it is asked for here. T3 can have taken the order and have no
        thread for it yet. If nobody says how it stands, its machine has an older harness, or somebody has steered it with the
        order, and T3 says how it ends."""
        now, late = self.now, one.began + UNSENT_S
        if stand := self.asked.get(one.reader):
            if stand["began"] or stand["status"] in t3_runs.FINISHED:
                return "", "", now + (30 if one.reader[1].startswith(readings.OURS) else UNSENT_S)  # fmt: skip
            return (NEVER, "", 0) if now >= late else ("", "", late)
        if not one.reader[1]:
            return (NEVER, "", 0) if now >= late else ("", "", late)
        if one.reader[0] in self.mute and now - _heard(self.state).get(one.reader[0], 0) > GONE_S:  # fmt: skip
            return GONE, "", 0
        return "", "", now + UNSENT_S

    def ended(self, one: Reading, hand: Hand) -> tuple[str, str, float]:
        lead = self.its.world.now(hand.lead)
        if one.why == readings.STOPPED and one.unit == hand.unit and self.its.renewed(lead, hand.unit) < one.when:  # fmt: skip
            return "", "its reader was stopped by somebody, so nobody begins by itself", self.now + UNSENT_S  # fmt: skip
        if one.why == readings.FULL:
            stand = self.asked.get(one.reader)
            if stand and stand["began"] and stand["status"] not in t3_runs.FINISHED:
                return "", "its account has room again, and its reader goes on", self.now + 30  # fmt: skip
            return EMPTY, "", 0
        if one.why in (readings.STOPPED, readings.NEEDLESS):
            return FIRST, "", 0
        if one.why == readings.GIVEN_UP:
            return HUNG, "", 0
        return FAILED if one.why.startswith(readings.BROKE) else SILENT, "", 0

    def by_hand(self, hand: Hand) -> str:
        """Whether somebody whom its lead has asked by hand reads it, or has read it. Then nobody begins beside them."""
        words, _ = who_read.known(self.state, self.now)
        if word := next((w for w in reversed(words) if w.at >= hand.at and _names_it(w, hand.tip)), None):  # fmt: skip
            _notes(self.state, hand, over=self.now, began=word.at, why="")
            return "it was read by somebody whom its lead has asked"
        world, about = self.its.world, _names(hand.unit)
        for who, (title, _) in world.titles.items():
            if about and about <= _names(title) and goes_on.reads(title) and world.states.get(who) in desk.WORKS:  # fmt: skip
                return "somebody whom its lead has asked reads it"
        return ""

    def takes(self, hand: Hand, code: str) -> Hand:
        """Choose who reads it now, and note it before anybody is asked to begin. If somebody else has handed in the same
        commit, their reader is just beginning. The same one reads what is new after a repair, and is asked once more if it has
        given no verdict. If it can't, it is another one. Its writer may just have got a call for the same commit, or a verdict
        may have come, and then nothing is noted."""
        if _hands(self.state, "tip = ? AND thread <> ? AND next <> ''", hand.tip, hand.thread):  # fmt: skip
            return _notes(self.state, hand, due=self.now + 30)
        causes = [
            *hand.causes,
            *([code] if code in CAUSES and code not in hand.causes else []),
        ]
        anew = code not in (FIRST, UNNAMED, SILENT) or bool(hand.avoid)
        piece, by = _piece(hand), author(hand)
        old = self.its.of(hand.tip)
        step = readings.chosen(self.its, (self.here, hand.thread), hand.lead, hand.unit, piece, by, asks(self.config, self.its, hand, self.now), anew=anew)  # fmt: skip
        if step.why or not step.place:
            return self.holds(hand, step.why, step.until, [*causes, *([NO_ROOM] if step.waits and NO_ROOM not in causes else [])], says=step.waits)  # fmt: skip
        place = step.place
        called = neighbours.name_here(self.state) if place.machine != self.here else ""
        if place.machine != self.here and not called:
            places.release(self.config, place.reservation)
            return self.holds(hand, "the reader would be on another machine, and none of them has said how it reaches this one", 0, causes)  # fmt: skip
        id_ = token_hex(4)
        order = f"{readings.OURS}{id_}"
        number = step.before.reader[1] if step.before else order
        order_ = reading_order if piece.repo in reading_order.HERE_FIRST else readings
        separate = self.its.separate()
        also = tuple(x for x in hand.about.get("merged", ()) if x not in separate)
        if also:
            piece = piece._replace(around=(("Read these merged commits in full", also), *piece.around))  # fmt: skip
        text = order_.task(id_, hand.unit, piece, step, called)
        model = {"instanceId": place.target["providerInstanceId"], "model": place.target["model"], "options": [{"id": key, "value": value} for key, value in place.target.get("options", {}).items()]}  # fmt: skip
        new = move_t3.New(order, number, place.project, readings.title(id_, hand.unit, step), text, model, "", False, "")  # fmt: skip
        about: Row = {
            "also": also,
            **{"id": id_, "at": self.now, "begun": 0, "code": code, "old": old.id if old else ""},
            **{"round": step.round, "attempt": step.attempt, "place": asdict(place), "new": new._asdict(), "goes_on": bool(step.before)},
        }  # fmt: skip
        with readings.writing(self.state) as db:
            free = db.execute(
                """UPDATE reading_hands SET next = ?1, due = ?2, causes = ?3 WHERE thread = ?4 AND tip = ?5 AND next = '' AND over = 0
                   AND NOT EXISTS (SELECT 1 FROM readings WHERE tip = ?5 AND state <> 'void' AND id <> ?6)""",
                (json.dumps(about), self.now + SHORT_S, json.dumps(causes), hand.thread, hand.tip, about["old"]),
            ).rowcount  # fmt: skip
            if free:
                ask = "UPDATE readings SET state = 'void', why = ?, told = 2 WHERE state = 'open' AND id IN (SELECT value FROM json_each(?))"
                db.execute(ask, (readings.GIVEN_UP, json.dumps(step.gives_up)))
                ask = "DELETE FROM readings WHERE began = 0 AND id <> ? AND id IN (SELECT value FROM json_each(?))"
                db.execute(ask, (about["old"], json.dumps(step.drops)))
        if not free:
            places.release(self.config, place.reservation)
            return hand._replace(next={})
        return hand._replace(next=about, causes=causes)

    def holds(self, hand: Hand, why: str, until: float, causes: list[str], says: bool = True) -> Hand:  # fmt: skip
        """Nobody can begin now. Its lead reads why and until when, and it is tried again by itself. After an hour it `says` so, unless its
        lead has heard already that they have to decide."""
        due = max(self.now + 30, min(until or float("inf"), self.now + AGAIN_S)) if says else self.soon(hand)  # fmt: skip
        said = f"No reader has begun for an hour: {why}"[: desk.LETTERS]
        asks_ = (x for x in self.its.world.asks if x.sender == (self.here, hand.thread) and x.unit == hand.unit)  # fmt: skip
        if says and self.now - hand.at > STUCK_S and not any(x.text.startswith(readings.STOOD[2]) and x.when > hand.at for x in asks_):  # fmt: skip
            desk.say(self.state, (self.here, hand.thread), self.its.world.now(hand.lead), hand.unit, self.now, directed=False, asks={desk.STUCK: (said, "it is tried again by itself")})  # fmt: skip
        return _notes(self.state, hand, why=why, due=due, causes=causes)

    def rests(self, hand: Hand, why: str, due: float) -> None:
        """Without a reader somebody may have read it by hand, and that is noted already."""
        one = self.its.of(hand.tip)
        began = {"began": one.began if one.state != VOID else 0.0} if one else {}
        _notes(self.state, hand, why=why, due=due, **began)

    def lets_go(self, hand: Hand) -> None:
        with suppress(*readings.broken()):
            places.release(self.config, hand.next["place"]["reservation"])

    def begins(self, hand: Hand) -> tuple[Hand, bool]:
        """Take the reader that was chosen as far as it gets. True if it was the wrong one, and somebody else has to be asked.
        Without an answer it has perhaps begun: the same order says it, and begins no second one. A machine with the version
        before gives no reader a second order, and only says that it is there, so another one begins. Whoever has pressed Stop
        wants nobody in its place, and if the first one still reads, its verdict counts."""
        its: Row = hand.next
        machine, thread = its["place"]["machine"], its["new"]["thread"]
        late = self.now - its["at"] > BEGINS_S
        if not its["begun"]:
            ask = {"do": "reader-begins", "new": its["new"], "target": its["place"]["target"], "reservation": its["place"]["reservation"], "lead": [self.here, hand.thread], "goes_on": its.get("goes_on", False), "mark": readings.mark(its["id"])}  # fmt: skip
            try:
                said = self.there(machine, ask)
            except handed.Unknown:
                said = {"how": "later"}
            except HarnessError:
                said = {"how": "away"}
            if said["how"] == "refused":
                self.lets_go(hand)
                return self.wrong(hand, AGAIN_S), True
            if said["how"] == "away":
                self.lets_go(hand)
                return self.wrong(hand, GONE_S, whole=True), True
            if said["how"] == "later":
                return (self.wrong(hand, GONE_S, whole=True, tells=True), True) if late else (_notes(self.state, hand, due=self.now + SHORT_S), False)  # fmt: skip
            its = cast(Row, {**its, "begun": self.now})
            hand = _notes(self.state, hand, next=its, due=self.now + SHORT_S)
            with suppress(*readings.broken()):
                stands_ = self.there(machine, {"do": "reader-stands", "readers": [[thread, readings.mark(its["id"])]]})  # fmt: skip
                self.asked |= {(machine, name): row for name, row in stands_["readers"].items()}  # fmt: skip
                if its.get("goes_on") and said["how"] == "there" and not stands_["readers"]:  # fmt: skip
                    self.lets_go(hand)
                    return self.wrong(hand, 0), True
        stand = self.asked.get((machine, thread))
        if stand and stand["status"] in ("failed", "cancelled", "interrupted", "rolled_back"):  # fmt: skip
            if stand.get("stopped") or stand["status"] == "cancelled":
                self.over(hand, None)
                return hand, False
            until = stand.get("until")
            seconds = readings.EMPTY_S if until is not None else AGAIN_S
            return self.wrong(hand, seconds, until=until or 0, tells=True, grows=until is None), True  # fmt: skip
        if stand and stand["began"]:
            if not self.admits(hand, stand["began"]):
                self.drops(hand)
            return hand, False
        if late and self.now - its["begun"] > BEGINS_S:
            return self.wrong(hand, AGAIN_S, tells=True, grows=True), True
        return _notes(self.state, hand, due=self.now + SHORT_S), False

    def wrong(self, hand: Hand, seconds: float, *, until: float = 0, whole: bool = False, tells: bool = False, grows: bool = False) -> Hand:  # fmt: skip
        """This one doesn't begin, and isn't asked again for so long, or `until` then. One that has begun and failed `grows`: each time
        twice as long. If it is there or may begin after all, it is told that it is over. It is told at once, or it begins after
        all while nobody else has room."""
        its = hand.next
        machine, who = its["place"]["machine"], its["place"]["target"]["providerInstanceId"]  # fmt: skip
        avoid = {(row[0], row[1]): row for row in hand.avoid}
        for one in goes_on.NAMES if whole else (who,):
            times = avoid.get((machine, one), [0, 0, 0, 0])[3] + grows
            end = until or self.now + seconds * 2 ** max(times - 1, 0)
            avoid[machine, one] = [machine, one, end, times]
        ends_ = [*hand.ends, *([_its(its)] if tells else [])]
        return self.tells_ends(_notes(self.state, hand, next={}, avoid=[*avoid.values()], ends=ends_))  # fmt: skip

    def admits(self, hand: Hand, began: float) -> bool:
        """The one write by which the piece goes from the first reader to this one. A verdict that was there before it counts, and so does
        a reader that somebody else with the same commit has got since this one was chosen. Then it doesn't get the piece. Its
        writer may have handed in a newer commit since. What has ended without a verdict lies open in T3 until somebody else has
        it, and T3 would let it go on once its account has room, also one of an older commit. So those are told now that it is
        over."""
        its = hand.next
        one = self.its.of(hand.tip)
        if one and one.state != VOID and one.id not in (its["old"], its["id"]):
            return False
        target, machine = its["place"]["target"], its["place"]["machine"]
        name, _ = self.its.world.told.get(machine, ("", 0.0))
        where = "" if machine == self.here else f" on {threads.one_line(name, 40) or 'another machine'}"  # fmt: skip
        model = f"{target['providerInstanceId']}/{target['model']}"
        because = f"because {CAUSES[its['code']]}" if its["code"] in CAUSES else ""
        about, ends_ = hand.about, [*hand.ends]
        with readings.writing(self.state) as db:
            ask = "SELECT id, state, reader, began FROM readings WHERE tip = ? AND state <> 'void'"
            was: tuple[str, str, str, float] | None = db.execute(ask, (hand.tip,)).fetchone()  # fmt: skip
            if was and was[0] == its["id"]:
                return True
            if was and (was[1] != OPEN or was[0] != its["old"]):
                return False
            ask = (
                "SELECT 1 FROM reading_hands WHERE thread = ? AND tip = ? AND over = 0"
            )
            if not db.execute(ask, (hand.thread, hand.tip)).fetchone():
                return False
            ask = """SELECT id, reader FROM readings WHERE (tip = ? OR (unit = ? AND why = ? AND ended > ?)) AND thread = ? AND state = 'void'
                      AND instr(reader, ?) > 0 AND reader <> ?"""
            its_own = f"{machine}\t{its['new']['thread']}"
            for id_, reader in db.execute(ask, (hand.tip, hand.unit, readings.FULL, self.now - 86_400, hand.thread, f"\t{readings.OURS}", its_own)):  # fmt: skip
                ends_.append([*neighbours.address(reader), readings.mark(id_)])
            if was:
                said = f"{readings.TAKEN}, {target['model']}{where} since {readings.clock(began)}, {because}"  # fmt: skip
                db.execute("UPDATE readings SET state = 'void', why = ?, ended = ?, told = 0 WHERE id = ?", (said, self.now, was[0]))  # fmt: skip
                if was[3] and was[2]:
                    ends_.append([*neighbours.address(was[2]), readings.mark(was[0])])  # fmt: skip
            db.execute(
                """INSERT INTO readings(id, thread, unit, lead, repo, base, tip, round, attempt, target, own, at, state, began, reader, model, why)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)""",
                (
                    *(its["id"], hand.thread, hand.unit, "\t".join(hand.lead)),
                    *(about["piece"]["repo"], about["piece"]["base"], hand.tip, its["round"], its["attempt"]),
                    *(json.dumps(target), "/".join(about["by"]), its["at"], began or self.now),
                    *(f"{machine}\t{its['new']['thread']}", model, because),
                ),
            )  # fmt: skip
            db.execute("DELETE FROM readings WHERE at < ?", (self.now - KEPT_S,))
            db.execute(
                """UPDATE reading_hands SET next = '', ends = ?, began = ?, why = '', due = ?,
                   about = json_set(about, '$.order', json(?)) WHERE thread = ? AND tip = ?""",
                (
                    json.dumps(ends_),
                    began,
                    self.now + SHORT_S,
                    json.dumps({its["id"]: its.get("also", [])}),
                    hand.thread,
                    hand.tip,
                ),
            )
        return True


def _its(next_: Row) -> list[str]:
    """Where the reader is that was about to begin, and its order, for `ends`."""
    return [
        next_["place"]["machine"],
        next_["new"]["thread"],
        readings.mark(next_["id"]),
    ]


def _names_it(word: who_read.Word, tip: str) -> bool:
    """Whether somebody who has read says it of this commit. They may name it in short, or as the end of a range."""
    ends_ = (id_.rpartition("..")[2] for id_ in word.ids)
    return any(len(end) >= 7 and (tip.startswith(end) or end.startswith(tip)) for end in ends_)  # fmt: skip


def _names(text: str) -> set[str]:
    """What a unit is called, for a comparison with a title: its ticket if it names one, or else its longer words."""
    if tickets := set(re.findall(r"\b[A-Z][A-Z0-9]+-\d+\b", text)):
        return tickets
    return {one for one in re.findall(r"[\w-]{4,}", text.lower())}


def _still(one: Reading) -> bool:
    """Whether its own reader can still give it a verdict (`readings.STILL`)."""
    return one.state == OPEN or (one.state == VOID and (one.why == readings.FULL or (one.why == readings.GIVEN_UP and not one.ended)))  # fmt: skip


def _judged(stand: Row, one: Reading, hand: Hand) -> Verdict | None:
    """What came of a reader of ours. Nothing as long as it runs."""
    if stand["status"] not in t3_runs.FINISHED:
        return None
    if stand["until"] is not None:
        return Verdict(VOID, [], readings.FULL, stand["until"])
    if stand["stopped"]:
        return Verdict(VOID, [], readings.STOPPED)
    by, model = one.model.partition("/")[::2]
    child = readings.Child(one.id, stand["status"], "", one.reader, by, model, "", stand["began"], stand["answer"])  # fmt: skip
    ran = [(x[0], x[1]) if x else None for x in stand["ran"]]
    said = readings.judged(child, one.tip, author(hand), ran, "")  # fmt: skip
    if said and said.state != VOID and (both := readings.hands(ran) & {*hand.about["wrote"]}):  # fmt: skip
        return Verdict(VOID, [], f"{', '.join(sorted(both))} has read it and has written a part of it")  # fmt: skip
    return said


class Wait(NamedTuple):
    """One hand-in: when it was said, when a reader first looked at it, 0 if none has yet, since when nobody has to any more, and what it
    waited for. Of a reader whom somebody has asked by hand only the end is known."""

    unit: str
    tip: str
    at: float
    began: float
    over: float
    causes: list[str]
    why: str


def all_waits(state: Path, since: float) -> list[Wait]:
    """The hand-ins of this machine since then, the oldest first. Of the time before this was kept only the causes are missing.
    What was handed in somebody whom its lead has asked by hand may have read, a newer one may have taken its place, and its
    lead may have dealt with it. That a reader has begun is noted with the hand-in only at the next look, so the calls count
    too."""
    found: dict[str, Wait] = {}
    words, _ = who_read.known(state, time.time())
    by_tip: defaultdict[str, list[who_read.Word]] = defaultdict(list)
    for word in words:
        for id_ in word.ids:
            by_tip[id_.rpartition("..")[2][:7]].append(word)
    marks = desk.world(state, threads.machine()).marks
    with migration_view.opened(desk.store(state)) as db:
        ask = "SELECT thread, unit, tip, at, lead(at, 1, 0) OVER (PARTITION BY thread, unit ORDER BY at) FROM desk_handed WHERE at > ? AND tip <> ''"
        known_ = db and db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'desk_handed'").fetchone()  # fmt: skip
        rows = db.execute(ask, (since,)).fetchall() if db and known_ else []
    for thread, unit, tip, at, newer in rows:
        read = next((w.at for w in by_tip[tip[:7]] if w.at >= at and _names_it(w, tip)), 0.0)  # fmt: skip
        mark = marks.get(desk.key(thread, unit))
        over = newer or (mark.first if mark and mark.over >= at else 0.0)
        found[tip[:SHORT]] = Wait(unit, tip, at, read, over, [], "")
    with migration_view.opened(readings.store(state)) as db:
        ask = """SELECT unit, tip, min(at), coalesce(min(CASE WHEN state <> 'void' AND began > 0 THEN began END), 0), json_group_array(why)
                   FROM readings WHERE at > ? GROUP BY thread, tip"""
        rows = db.execute(ask, (since,)).fetchall() if db else []
    for unit, tip, at, began, whys in rows:
        last = found.get(tip[:SHORT], Wait(unit, tip, at, 0, 0, [], ""))
        causes = [EMPTY] if readings.FULL in json.loads(whys) else []
        found[tip[:SHORT]] = last._replace(at=min(at, last.at), began=began or last.began, causes=causes)  # fmt: skip
    for one in _hands(state, "at > ?", since):
        last = found.get(one.tip[:SHORT])
        began = one.began or (last.began if last else 0.0)
        found[one.tip[:SHORT]] = Wait(one.unit, one.tip, one.at, began, one.over, one.causes, one.why)  # fmt: skip
    return sorted(found.values(), key=lambda one: one.at)


def tells(state: Path, said: Row) -> Row:
    """The same for another machine that asks."""
    return {"ok": True, "waits": [[*one] for one in all_waits(state, float(said["since"]))]}  # fmt: skip


def counted(waits_: Collection[Wait], now: float) -> Row:
    """The numbers of some hand-ins: how long until somebody looked, how many nobody has read, and what they waited for."""
    took = sorted(one.began - one.at for one in waits_ if one.began)
    unread = [one for one in waits_ if not one.began and not one.over]

    def share(part: float) -> float:
        return round(took[min(len(took) - 1, int(part * len(took)))] / 60, 1) if took else 0.0  # fmt: skip

    return {
        **{"hand_ins": len(waits_), "read": len(took), "half_min": share(0.5), "nine_of_ten_min": share(0.9)},
        **{"over_an_hour": sum(one > 3600 for one in took) + sum(now - one.at > 3600 for one in unread)},
        **{"unread": len(unread), "put_away": sum(bool(one.over and not one.began) for one in waits_)},
        **{"causes": dict(Counter(code for one in waits_ for code in one.causes).most_common())},
    }  # fmt: skip
