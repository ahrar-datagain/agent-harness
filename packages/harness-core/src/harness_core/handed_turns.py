"""A thread that somebody has begun says itself that its turn has ended, and whoever began it hears that by themselves.

T3 tells of a thread that was launched how its first turn ended, and nothing after that. In 33 hours 40 threads had come to
rest without a word to their lead, one of them for eleven hours, and the lead found out by looking.

Each provider calls a hook when a turn ends, also when T3 is silent or gone. That one knows more than T3: the last words, a
command that still runs in the background, and that an account is empty. Where no hook has said anything, what T3 has
written down counts, a while later.

**Whoever has said something is not told on.** Only of a thread that has ended its turn without a message or a line for the
desk since its lead wrote to it, the lead reads one line, once for each message. Nobody but the thread that began the work
is told, so two that write to each other never wake each other."""

import itertools
import re
import sqlite3
from collections.abc import Collection, Mapping
from contextlib import suppress
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from harness_core import desk, handed, neighbours, readings, t3_runs, threads, who_hears
from harness_core.errors import HarnessError
from harness_core.handed import Turn, World
from harness_core.neighbours import Row, since
from harness_core.threads import Address

ENDED, LIMIT, SIGNED_OUT, ERROR, BROKEN_OFF = "ended", "limit", "signed_out", "error", "broken_off"  # fmt: skip
HOW: Final = {
    ENDED: "has ended its turn",
    LIMIT: "has STOPPED, because its account has no room left",
    SIGNED_OUT: "has STOPPED, because its account is signed out",
    ERROR: "has STOPPED with an error",
    BROKEN_OFF: "was stopped by hand",
    # Only T3 has noted it.
    "": "rests",
}
LOOKED_AT: Final = 2000
GRACE_S: Final = 90
"""So long a message may be on its way that the thread has sent before."""
LATER_S: Final = 30
"""So much later than the hook T3 can write down the same end. What is later still is another turn."""
LONG_S: Final = 600
"""So long, if only T3 says that it rests. It may still have something in the background. And so long after an error: the hook
knows that before T3 does, and T3 brings it to the desk of the lead after five minutes. This one is for when T3 is silent."""
_STUCK: Final = (desk.STOPPED, "limit")
"""What lies on a desk of a thread that has stopped with an error."""
_PASSED: Final = {
    **{who_hears.SETTLED: "is settled", who_hears.DONE: "has done its task"},
    who_hears.CANCELLED: "was stopped by hand",
    who_hears.FAILED: "has stopped with an error",
    who_hears.HELD: "gets nothing, because T3 holds back what comes for it",
    who_hears.ITSELF: "is the thread itself by now",
}
_ERRORS: Final = {
    **{"rate_limit": LIMIT, "billing_error": LIMIT},
    **{"authentication_failed": SIGNED_OUT, "oauth_org_not_allowed": SIGNED_OUT},
}

_MESSAGES: Final = "orchestration_v2_projection_messages"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _MESSAGES: dict.fromkeys(
        ("thread_id", "role", "updated_at", "payload_json"), "TEXT"
    )  # fmt: skip
}
_INDEXES: Final = {
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id")
}
# What T3 itself has brought to this thread: how the first turn of one ended that it had launched.
_BROUGHT: Final = f"""
    SELECT json_extract(m.payload_json, '$.text') FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND m.updated_at >= ? AND json_valid(m.payload_json)
       AND json_extract(m.payload_json, '$.creationSource') = 'server'
"""


# ---- What a thread says of itself ---------------------------------------------------------------------------------------


def _words(text: object) -> str:
    """Its last words, as far as they fit into a line. They go to other machines, so nothing goes that looks like a password."""
    from harness_core import credential_text

    said = text if isinstance(text, str) else ""
    # A line has room for no more, and an answer can be as long as a book.
    said = said[:LOOKED_AT]
    if credential_text.find(said):
        return ""
    # Without the marks of a page, which only take room in a line.
    return threads.one_line(re.sub(r"[*#`|]+|\[([^\]]*)\]\([^)]*\)", r"\1", said), 240)


def _end(event: str, said: Mapping[str, Any]) -> tuple[str, int, str]:
    """How the turn ended, how much of it goes on in the background, and its last words. As each provider calls it."""
    if event == "StopFailure":
        return _ERRORS.get(str(said.get("error")), ERROR), 0, _words(said.get("last_assistant_message"))  # fmt: skip
    why = str(said.get("terminationReason") or "").upper()
    if why.endswith("ERROR"):
        return ERROR, 0, _words(said.get("error"))
    if why.endswith("USER_CANCELED"):
        return BROKEN_OFF, 0, ""
    behind: object = said.get("background_tasks")
    count = len(behind) if isinstance(behind, list) else 0  # pyright: ignore[reportUnknownArgumentType]
    # Antigravity only says whether there is anything.
    count = count or int(said.get("fullyIdle") is False)
    return ENDED, count, _words(said.get("last_assistant_message") or said.get("finalModelOutput"))  # fmt: skip


def begins(state: Path, thread: str, now: float) -> None:
    with handed.writing(state, handed.HOOK_S) as db:
        db.execute(
            "INSERT INTO handed_turns(thread, began, ended, how, behind, said) VALUES(?1, ?2, 0, '', 0, '') ON CONFLICT(thread) DO UPDATE SET began = ?2",
            (thread, now),
        )


def at_end(event: str, said: Mapping[str, Any], state: Path, thread: str, now: float) -> None:  # fmt: skip
    """For the hook at the end of a turn. It says nothing and stops nothing. The other machines hear of it at once."""
    how, behind, words = _end(event, said)
    # The turn is over, so nobody waits for the next step. It may take a moment longer than a hook between two steps.
    with handed.writing(state, 2) as db:
        db.execute(
            """INSERT INTO handed_turns(thread, began, ended, how, behind, said) VALUES(?1, 0, ?2, ?3, ?4, ?5) ON CONFLICT(thread) DO UPDATE SET
               ended = ?2, how = ?3, behind = ?4, said = ?5""",
            (thread, now, how, behind, words),
        )
    if neighbours.wants(state, str(Path.home()), now):
        neighbours.begin()


# ---- What its machine says of it ----------------------------------------------------------------------------------------


def everywhere(
    state: Path,
    found: Collection[threads.Thread],
    heard: Mapping[str, float],
    now: float,
    *,
    rested: Mapping[str, threads.Thread] = MappingProxyType({}),
) -> list[Row]:
    """When the lead last wrote and how the turn ended, also if T3 has already settled a remote helper.
    T3 tells of its own children itself."""
    # Of a reader that the harness has begun its writer hears the verdict, and nothing twice.
    recent = {
        one.id: one
        for one in itertools.chain(found, rested.values())
        if not one.finished
        and one.last > now - handed.KEPT_S
        and not one.id.startswith(readings.OURS)
    }
    if not recent or not (here := threads.machine()):
        return []
    with handed.reading(state) as db:
        rows = db.execute("SELECT * FROM handed_turns").fetchall() if db else []
    turns = {row[0]: row[1:] for row in rows}
    news: list[tuple[str, float]] = []
    world = desk.world(state, here)
    wrote: dict[tuple[str, Address], float] = {}
    for pair, when in heard.items():
        to, _, sender = pair.partition("\t")
        key = to, who_hears.whose(world, neighbours.address(sender))
        wrote[key] = max(wrote.get(key, 0.0), when)
    out: list[Row] = []
    for id_, one in recent.items():
        if not (lead := who_hears.leads(world, (here, id_))):
            continue
        began, ended, how, behind, words, before = turns.get(id_, (0.0, 0.0, "", 0, "", 0.0))  # fmt: skip
        # Whoever is above writes as well if the lead can't. The list knows only a day of it, so the last time is kept here. 0
        # is a message from before all of this.
        up = who_hears.of(world, (here, id_), waited=who_hears.HOUR_S)
        chain = (lead, up.whom, *(who for who, _ in up.passed))
        at = max(before, *(wrote.get((id_, who), 0.0) for who in chain if who))
        works = one.state in (*desk.WORKS, "queued")
        # A message of the lead begins a turn as well, also if the hook at its beginning did not come through.
        began = max(began, at)
        if id_ in rested:
            # Settlement can update the thread long after its turn. The recorded start tells which hook belongs to it.
            if began >= one.last:
                continue
            stale = ended < one.began
            if not stale and (behind or how != ENDED or ended <= began):
                continue
        else:
            stale = one.last > ended + (LATER_S if works else 2 * LATER_S)
        if at != before:
            news.append((id_, at))
        if ended <= began or stale:
            # No hook has said how the last turn ended, or nobody has trusted them. What T3 has noted since then counts.
            over = not works and one.last > began
            ended = one.last if over else 0.0
            how, behind, words = ERROR if over and one.state == "failed" else "", 0, ""
        out.append(
            {
                **{"thread": id_, "wrote": at, "how": how},
                **{"unit": desk.unit_of(one.title), "title": one.title},
                "ended": 0.0 if behind else ended,
                "said": "" if behind else words,
            }
        )
    if news:
        with handed.writing(state) as db:
            # Bind the original floats directly. Even the last bit of the message time is part of the receipt ID.
            size = db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) // 2
            for group in itertools.batched(news, size):
                values = ",".join(["(?, 0, 0, '', 0, '', ?)"] * len(group))
                # harness: allow-loop-io one insert per batch of bound message times
                db.execute(
                    f"""INSERT INTO handed_turns(thread, began, ended, how, behind, said, wrote) VALUES {values}
                        ON CONFLICT(thread) DO UPDATE SET wrote = excluded.wrote""",
                    tuple(itertools.chain.from_iterable(group)),
                )
    return sorted(out, key=lambda row: -max(row["wrote"], row["ended"]))[: handed.MOST]


# ---- Whoever began it hears it ------------------------------------------------------------------------------------------


_TITLE: Final = re.compile(r"Delegated task '(.+?)' \[")


def _brought(thread: str, since_: float) -> list[str]:
    """The titles of the threads of which T3 has told this one how they ended, as far as it writes them out."""
    from datetime import UTC, datetime

    begin = datetime.fromtimestamp(since_, UTC).isoformat()[:19]
    with (
        suppress(OSError, sqlite3.Error, HarnessError),
        t3_runs.table_reader(
            _COLUMNS, _INDEXES, functions=("json_extract", "json_valid")
        ) as db,  # fmt: skip
    ):
        texts = [threads.one_line(row[0], 600) for row in db.execute(_BROUGHT, (thread, begin))]  # fmt: skip
        return [found[1] for text in texts if (found := _TITLE.match(text))]
    return []


def _same(title: str, brought: str) -> bool:
    """Whether T3 means this thread. It cuts a long title, and so does the list."""
    short = brought.rstrip(".…")
    if short != brought and len(short) >= 8:
        return title.startswith(short)
    return title == threads.one_line(brought)


def candidates(found: World, mine: Address, now: float) -> list[Turn]:
    """Threads that this one has begun, that have ended a turn since it wrote to them, and of which it has not read that."""
    if not found.turns or not who_hears.may_lead(found.board, mine):
        return []
    since_ = max(found.since, now - handed.OLD_S)
    return [
        turn
        for turn in found.turns
        if turn.ended > max(turn.wrote, since_)
        and not found.has_read(turn.id, mine)
        and found.tells(turn, mine)
    ]


def told(found: World, turn: Turn) -> set[Address]:
    """To whom a thread has said a word since: in a message, or itself on the desk. A message is for whoever got it, at the
    address that they had then. Whoever leads in their place never saw it. What is on the desk is theirs as well."""
    board = found.board
    who, since_ = who_hears.whose(board, turn.who), turn.wrote or turn.ended - threads.HEARD_S  # fmt: skip

    def its(sender: Address, when: float) -> bool:
        return when >= since_ and who_hears.whose(board, sender) == who

    asks = (ask for ask in board.asks if ask.kind in desk.KINDS)
    return {
        *(
            (board.here, to)
            for (to, sender), when in board.heard.items()
            if its(sender, when)
        ),  # fmt: skip
        *(
            who_hears.whose(board, one.lead)
            for one in (*board.lines, *asks)
            if its(one.sender, one.when)
        ),  # fmt: skip
    }


def heard(found: World, turn: Turn) -> set[Address]:
    """Who has had this end, of all that lead the thread or have led it: they have read it, or the thread told them itself.
    Each at the address that they had then.

    Nobody else counts, wherever this is asked. A thread writes to others as well, on whichever machine, and its lead knows
    nothing of that."""
    if not (hears := found.hears(turn)):
        return set()
    # Whoever hears it now, those that it has passed because they can't, and in whose place each of them leads. Whoever had
    # handed over before the lead wrote to it last has nothing to do with what came of that.
    board, lead = found.board, {who for who in (hears.whom, *(who for who, _ in hears.passed)) if who}  # fmt: skip
    lead |= {old for who in lead for old in who_hears.before(board, who) if who_hears.whose(board, old, turn.wrote) == who}  # fmt: skip
    return {who for who in (*found.read.get(turn.id, ()), *told(found, turn)) if found.now(who) in lead}  # fmt: skip


def silent(found: World, mine: Address, now: float) -> tuple[list[Turn], float]:
    """Those of them that have not said a word to it since then, the oldest first. And in how many seconds the next one
    counts, whose message may still be on its way. 0 if there is none."""
    # Whoever looks from outside has put it on the desk as stuck.
    stuck = {found.now(ask.sender) for ask in found.board.asks if ask.kind in _STUCK}
    new = [turn for turn in candidates(found, mine, now) if found.now(turn.who) not in stuck]  # fmt: skip
    new = [turn for turn in new if not any(who_hears.same(found.board, who, mine) for who in told(found, turn))]  # fmt: skip
    left = {turn: turn.ended + (GRACE_S if turn.how in (ENDED, BROKEN_OFF) else LONG_S) - now for turn in new}  # fmt: skip
    soon = min((wait for wait in left.values() if wait > 0), default=0)
    if new := [turn for turn in new if left[turn] <= 0]:
        brought = _brought(mine[1], min(turn.ended for turn in new) - 60)
        new = [
            turn for turn in new if not any(_same(turn.title, name) for name in brought)
        ]
    return sorted(new, key=lambda turn: turn.ended), soon


def by_hand(turn: Turn, found: World) -> bool:
    """Whether somebody has stopped it. Only one provider has a hook for that, and of the others T3 says it. Its lead reads that at a
    step of their own, and nobody wakes them for it."""
    return turn.how == BROKEN_OFF or found.board.states.get(found.now(turn.who)) in threads.BY_HAND  # fmt: skip


def _how(turn: Turn, found: World) -> str:
    return HOW[BROKEN_OFF if by_hand(turn, found) else turn.how]


def _where(turn: Turn, found: World) -> tuple[Address, str]:
    who = found.now(turn.who)
    name = found.names.get(who[0], "another machine")
    return who, turn.unit if who[0] == found.here else f"{turn.unit} on {name}"


def stands(turn: Turn, found: World, now: float) -> str:
    """For the list. What nobody knows is never called working."""
    who, name = _where(turn, found)
    wrote = f", you wrote {since(now - turn.wrote)} ago" if turn.wrote else ""
    quiet = now - found.heard.get(who[0], 0)
    if turn.ended > turn.wrote:
        return f"{name}: {_how(turn, found)}, {since(now - turn.ended)} ago"
    if quiet > handed.SILENT_S:
        return f"{name}: nobody knows, that machine was last heard {since(quiet)} ago{wrote}"  # fmt: skip
    return f"{name}: works{wrote}"


def line(turn: Turn, found: World, now: float) -> str:
    (machine, thread), name = _where(turn, found)
    words = f' Its last words: "{turn.said}"' if turn.said else ""
    way = f' Read it: `t3_thread_read(threadId="{thread}", environmentId="{machine}")`.' if not turn.said else ""  # fmt: skip
    # Whoever leads it can't hear it, so it has gone to whoever is above.
    passed = to.passed if (to := found.hears(turn)) else []
    why = f" You read this because its lead {_PASSED[passed[0][1]]}." if passed else ""
    return f"{name} {_how(turn, found)}, {since(now - turn.ended)} ago, without a word to you.{why}{words}{way}"
