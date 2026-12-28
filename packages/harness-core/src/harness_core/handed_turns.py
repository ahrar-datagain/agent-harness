"""A thread that somebody has begun says itself that its turn has ended, and whoever began it hears that by themselves.

T3 tells of a thread that was launched how its first turn ended, and nothing after that. In 33 hours 40 threads had come to
rest without a word to their lead, one of them for eleven hours, and the lead found out by looking.

Each provider calls a hook when a turn ends, also when T3 is silent or gone. That one knows more than T3: the last words, a
command that still runs in the background, and that an account is empty. Where no hook has said anything, what T3 has
written down counts, a while later.

**Whoever has said something is not told on.** Only of a thread that has ended its turn without a message or a line for the
desk since its lead wrote to it, the lead reads one line, once for each run. Nobody but the thread that began the work
is told, so two that write to each other never wake each other."""

import itertools
import json
import re
import sqlite3
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Collection, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, NamedTuple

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


_RUNS: Final = "orchestration_v2_projection_runs"
_RUN_INDEX: Final = _RUNS + "_thread_ordinal_idx"
_RUN_COLUMNS: Final = {
    _RUNS: {
        **dict.fromkeys(
            (
                "thread_id",
                "run_id",
                "status",
                "requested_at",
                "completed_at",
                "payload_json",
            ),
            "TEXT",
        ),
        "ordinal": "INTEGER",
    }
}
_RUN_INDEXES: Final = {_RUN_INDEX: ("thread_id", "ordinal")}


def _running(thread: str) -> str:
    """Bind the two hooks independently. A timestamp alone cannot identify a late or overlapping hook."""
    with (
        suppress(OSError, sqlite3.Error, HarnessError),
        t3_runs.table_reader(
            _RUN_COLUMNS,
            {_RUNS + "_thread_status_idx": ("thread_id", "status")},
            functions=(),
            wait=handed.HOOK_S,
        ) as db,
    ):
        rows = db.execute(
            f"SELECT run_id, requested_at FROM {_RUNS} INDEXED BY {_RUNS}_thread_status_idx WHERE thread_id=? AND status='running' LIMIT 2",
            (thread,),
        ).fetchall()
        if len(rows) == 1:
            return desk.key(*rows[0])
    return ""


def begins(state: Path, thread: str, now: float) -> None:
    run = _running(thread)
    with handed.writing(state, handed.HOOK_S) as db:
        if run:
            db.execute(
                "INSERT OR IGNORE INTO handed_ends VALUES(?1, ?2, ?3, ?3, '', 0, '')",
                (thread, run, now),
            )
        db.execute(
            "INSERT INTO handed_turns(thread, began, ended, how, behind, said) VALUES(?1, ?2, 0, '', 0, '') ON CONFLICT(thread) DO UPDATE SET began = ?2",
            (thread, now),
        )


def at_end(event: str, said: Mapping[str, Any], state: Path, thread: str, now: float) -> None:  # fmt: skip
    """For the hook at the end of a turn. It says nothing and stops nothing. The other machines hear of it at once."""
    how, behind, words = _end(event, said)
    run = _running(thread)
    # The turn is over, so nobody waits for the next step. It may take a moment longer than a hook between two steps.
    with handed.writing(state, 2) as db:
        db.execute("DELETE FROM handed_ends WHERE ended < ?", (now - handed.KEPT_S,))
        db.execute(
            """INSERT INTO handed_turns(thread, began, ended, how, behind, said) VALUES(?1, 0, ?2, ?3, ?4, ?5) ON CONFLICT(thread) DO UPDATE SET
               ended = ?2, how = ?3, behind = ?4, said = ?5""",
            (thread, now, how, behind, words),
        )
        db.execute(
            """INSERT OR IGNORE INTO handed_ends
               SELECT thread, CASE WHEN EXISTS (
                   SELECT 1 FROM handed_ends e WHERE e.thread = t.thread AND e.run = ? AND e.began = t.began AND e.how = ''
               ) THEN ? ELSE '' END, began, ended, how, behind, said FROM handed_turns t WHERE thread = ?""",
            (run, run, thread),
        )
    if neighbours.wants(state, str(Path.home()), now):
        neighbours.begin()


# ---- What its machine says of it ----------------------------------------------------------------------------------------


def _since(state: Path, now: float) -> float:
    """One durable boundary on the producing clock, including an empty first look."""
    ask = "SELECT at FROM handed_read WHERE id = ? AND thread = ''"
    with handed.reading(state) as db:
        if db and (row := db.execute(ask, (handed.OUTCOMES,)).fetchone()):
            return row[0]
    with handed.writing(state) as db:
        db.execute(
            "INSERT OR IGNORE INTO handed_read VALUES(?, '', ?)", (handed.OUTCOMES, now)
        )
        return db.execute(ask, (handed.OUTCOMES,)).fetchone()[0]


# Restrict the ordinal walk to the retention window. A very long run can have begun before it.
_HISTORY: Final = f"""
    SELECT r.thread_id, r.run_id, r.requested_at, {threads.started("r")}, r.completed_at, r.status
      FROM json_each(?1) k CROSS JOIN {_RUNS} r INDEXED BY {_RUN_INDEX}
     WHERE r.thread_id = k.value AND r.ordinal > coalesce((
           SELECT x.ordinal FROM {_RUNS} x INDEXED BY {_RUN_INDEX}
            WHERE x.thread_id = k.value AND x.completed_at < ?2 ORDER BY x.ordinal DESC LIMIT 1), -1)
       AND {threads.began("r")}
     ORDER BY r.thread_id, r.ordinal
"""
_SENT: Final = f"""
    SELECT m.thread_id, m.updated_at, json_extract(m.payload_json, '$.senderThreadId'),
           json_extract(m.payload_json, '$.linkedSender.environmentId'), json_extract(m.payload_json, '$.linkedSender.threadId')
      FROM json_each(?1) k CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = k.value AND m.role = 'user' AND m.updated_at >= ?2 AND json_valid(m.payload_json)
     ORDER BY m.thread_id, m.updated_at
"""


class _Hook(NamedTuple):
    began: float
    ended: float
    how: str
    behind: int
    said: str


def _time(value: object) -> float:
    with suppress(ValueError, OverflowError, OSError):
        return datetime.fromisoformat(str(value)).timestamp()
    return 0.0


def _evidence(
    bound: list[_Hook], unknown: list[_Hook], began: float, ended: float, how: str
) -> tuple[str, float, str, str]:
    """Only a pair of hooks bound to this run can supply its words. Ambiguity can delay it, never clear a hold."""
    first = bisect_left(unknown, began, key=lambda hook: hook.ended)
    last = bisect_right(unknown, ended, key=lambda hook: hook.ended)
    for hook in unknown[first:last]:
        if hook.behind or hook.how not in (ENDED, how):
            return how, ended, "", "unproved"
    matching = [hook for hook in bound if began <= hook.began <= hook.ended <= ended]
    if not matching:
        return how, ended, "", ""
    if any(hook.how in (BROKEN_OFF, LIMIT, SIGNED_OUT) for hook in matching):
        return how, ended, "", "provider"
    if matching[-1].behind:
        return how, ended, "", "background"
    # The first clean end is stable across duplicate calls. A new completion releases an earlier background hold.
    clean = [hook for hook in matching if not hook.behind]
    end = clean[0]
    if any(hook.how != end.how or hook.said != end.said for hook in clean):
        return how, ended, "", "unproved"
    if end.how == ERROR and how != ERROR:
        return ERROR, end.ended, end.said, "unproved"
    return how or end.how, end.ended, end.said if not how or how == end.how else "", ""


def _outcomes(
    state: Path,
    board: desk.World,
    recent: Mapping[str, threads.Thread],
    rested: Mapping[str, threads.Thread],
    latest: Mapping[str, tuple[Any, ...]],
    since: float,
    now: float,
) -> list[Row]:
    """One observation per actual run, including turns begun and ended between consecutive looks."""
    here = board.here
    launch = {
        name: origin
        for name, one in recent.items()
        if not one.moving
        and one.state not in threads.BY_HAND
        and (origin := board.led.get((here, name)))
        and origin != desk.NOBODY
    }
    if not launch:
        return []
    cutoff = now - handed.KEPT_S
    names = json.dumps(sorted(launch))
    args = (names, datetime.fromtimestamp(cutoff, UTC).isoformat()[:19])
    with t3_runs.table_reader(
        {**_RUN_COLUMNS, **_COLUMNS},
        {**_RUN_INDEXES, **_INDEXES},
        functions=("json_extract", "json_valid", "coalesce"),
    ) as db:
        runs = db.execute(_HISTORY, args).fetchall()
        messages = db.execute(_SENT, args).fetchall()

    wrote: dict[str, list[float]] = defaultdict(list)
    for name, at, local, machine, linked in messages:
        sender = (machine, linked) if linked else (here, local)
        if not all(isinstance(part, str) and part for part in sender):
            continue
        lead = who_hears.leads(board, (here, name))
        if sender == launch[name] or who_hears.whose(board, sender) == lead:
            wrote[name].append(_time(at))

    hooks: dict[tuple[str, str], list[_Hook]] = defaultdict(list)
    with handed.reading(state) as db:
        if (
            db
            and db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='handed_ends'"
            ).fetchone()
        ):
            rows = db.execute(
                """SELECT thread, run, began, ended, how, behind, said FROM handed_ends
                                 WHERE thread IN (SELECT value FROM json_each(?)) AND ended >= ? AND how <> ''
                                 ORDER BY thread, run, ended""",
                (names, cutoff),
            )
            for name, run, *values in rows:
                hooks[name, run].append(_Hook(*values))

    # An older writer can have left a provider hold with no history row. It can disprove a
    # clean end, but cannot supply words for a specific run.
    known = {(name, hook.ended) for (name, _), items in hooks.items() for hook in items}
    for name in launch:
        if name in latest:
            hook = _Hook(*latest[name][:5])
            if hook.ended >= cutoff and (name, hook.ended) not in known:
                unknown = hooks[name, ""]
                unknown.append(hook)
                unknown.sort(key=lambda item: item.ended)
    results: list[Row] = []
    seen: set[str] = set()
    missing = {key for key in hooks if key[1]}
    for name, run, request, start, end, status in runs:
        one = recent[name]
        key = name, desk.key(run, request)
        missing.discard(key)
        requested, began, ended = map(_time, (request, start, end))
        if status not in ("completed", "failed") or ended and ended < cutoff:
            continue
        if one.began and began > one.began:
            # The look of this thread was earlier than the query of its runs.
            continue
        if began == one.began:
            seen.add(name)
        held, words = "", ""
        how = ERROR if status == "failed" else ""
        if not run or not 0 < requested <= began <= ended:
            held = "unproved"
        else:
            how, ended, words, held = _evidence(
                hooks.get(key, []), hooks.get((name, ""), []), began, ended, how
            )
        times = wrote.get(name, [])
        at = times[index - 1] if (index := bisect_right(times, ended)) else 0.0
        results.append(
            dict(
                thread=name,
                unit=desk.unit_of(one.title),
                title=one.title,
                wrote=at,
                ended=ended,
                how=how,
                said=words,
                launch="\t".join(launch[name]),
                run=run or "",
                requested=requested,
                began=began,
                since=since,
                held=held,
            )
        )
    # A pruned projection can leave only the hook. Say what cannot be proved, without attributing its text.
    gaps = {name for name, _ in missing}
    gaps.update(
        name for name in launch.keys() & rested.keys() if rested[name].state == "new"
    )
    gaps.update(
        name
        for name in launch.keys() - seen
        if recent[name].state in ("completed", "failed")
        and (not recent[name].began or recent[name].began >= cutoff)
    )
    for name in sorted(gaps):
        one = recent[name]
        results.append(
            dict(
                thread=name,
                unit=desk.unit_of(one.title),
                title=one.title,
                wrote=0.0,
                ended=0.0,
                how=ERROR if one.state == "failed" else "",
                said="",
                launch="\t".join(launch[name]),
                run="",
                requested=0.0,
                began=one.began,
                since=since,
                held="unproved",
            )
        )
    return results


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
    if not (here := threads.machine()):
        return []
    since = _since(state, now)
    if not recent:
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
        if id_ in rested:
            continue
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
                        ON CONFLICT(thread) DO UPDATE SET wrote = max(handed_turns.wrote, excluded.wrote)""",
                    tuple(itertools.chain.from_iterable(group)),
                )
    # Only the old view has one row per helper. Old readers never see the newly recovered history.
    current = sorted(out, key=lambda row: -max(row["wrote"], row["ended"]))[
        : handed.MOST
    ]
    return current + _outcomes(state, world, recent, rested, turns, since, now)


# ---- Whoever began it hears it ------------------------------------------------------------------------------------------


_TITLE: Final = re.compile(r"Delegated task '(.+?)' \[")


def _brought(thread: str, since_: float) -> list[str]:
    """The titles of the threads of which T3 has told this one how they ended, as far as it writes them out."""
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


def proven(found: World, turn: Turn) -> bool:
    """A historical observation stays readable. Only fresh, consistent evidence permits delivery."""
    if turn.held or not turn.complete:
        return False
    board, who = found.board, turn.who
    if not turn.launch:
        # The previous reader had no run evidence for automatically settled helpers.
        return (
            board.states.get(who) in ("completed", "failed", *threads.BY_HAND)
            and turn.how not in (LIMIT, SIGNED_OUT)
            and who not in board.moving
            and who not in board.queue_held
            and not board.machines.get(who[0], "unknown")
        )
    state = board.states.get(who, board.rested.get(who))
    return bool(
        turn.run
        and not board.machines.get(who[0], "unknown")
        and who[0] not in board.unseen
        and board.began.get(who, 0) >= turn.began - desk.NEAR_S
        and turn.how not in (BROKEN_OFF, LIMIT, SIGNED_OUT)
        and who not in board.done
        and state in ("completed", "failed")
        and who not in board.moving
        and who not in board.queue_held
        and found.now(who) == who
        and board.led.get(who) == turn.launch
    )


def backfill(found: World, turn: Turn, now: float) -> bool:
    """Both clocks exclude earlier ends, even when a relay could only keep the last message."""
    return turn.history or (
        turn.complete and turn.ended <= found.noted.get(handed.OUTCOMES, now)
    )


def candidates(
    found: World, mine: Address, now: float, *, at_step: bool = False
) -> list[Turn]:
    """Keep history for explicit reads. Never grant permission to wake during backfill."""
    if not found.turns or not who_hears.may_lead(found.board, mine):
        return []
    since_ = max(found.since, now - handed.OLD_S)
    return [
        turn
        for turn in found.turns
        if (
            at_step
            and turn.how == ERROR
            or turn.ended > since_
            and (not backfill(found, turn, now) or at_step and by_hand(turn, found))
        )
        and proven(found, turn)
        and not found.has_read(turn.id, mine)
        and not found.has_read("notice:" + turn.id, mine)
        and found.tells(turn, mine)
    ]


def told(found: World, turn: Turn) -> set[Address]:
    """A direct message belongs to its actual recipient. A later run cannot speak for an earlier one."""
    board = found.board
    if found.replies is None:
        replies: dict[Address, list[tuple[float, Address]]] = defaultdict(list)
        for (to, sender), when in board.heard.items():
            replies[found.now(sender)].append((when, (board.here, to)))
        asks = (ask for ask in board.asks if ask.kind in desk.KINDS)
        for one in (*board.lines, *asks):
            to = one.original or one.lead
            recipient = (
                found.now(to)
                if one.route == desk.ONCE
                else who_hears.whose(board, one.lead)
            )
            replies[found.now(one.sender)].append((one.when, recipient))
        found.replies = {who: sorted(items) for who, items in replies.items()}
    items = found.replies.get(found.now(turn.who), [])
    start = max(turn.began, turn.wrote) or turn.ended - threads.HEARD_S
    first = bisect_left(items, start, key=lambda item: item[0])
    last = (
        bisect_right(items, turn.ended + desk.NEAR_S, key=lambda item: item[0])
        if turn.run
        else len(items)
    )
    return {to for _, to in items[first:last]}


def _leads(found: World, turn: Turn) -> set[Address]:
    """The current and proven former recipients for this thread."""
    if not (hears := found.hears(turn)):
        return set()
    # Whoever hears it now, those that it has passed because they can't, and in whose place each of them leads. Whoever had
    # handed over before the lead wrote to it last has nothing to do with what came of that.
    board, lead = found.board, {who for who in (hears.whom, *(who for who, _ in hears.passed)) if who}  # fmt: skip
    lead |= {old for who in lead for old in who_hears.before(board, who) if who_hears.whose(board, old, turn.wrote) == who}  # fmt: skip
    if turn.launch:
        lead.add(found.now(turn.launch))
        lead.update(found.assigned(turn.who))
    return lead


def earlier_receipt(found: World, turn: Turn) -> bool:
    """An old relay can deliver just the last-message view before the complete part arrives.

    Neither a count nor an individual line identifies a run. Never manufacture a run receipt
    from either. A later end on a known clock is independent. A relayed receipt without a clock
    leaves the question open.
    """
    for key in turn.legacy_keys():
        if not (read := found.read.get(key)):
            continue
        leads = _leads(found, turn)
        for actor in read:
            at = found.received.get((key, actor))
            if found.now(actor) in leads and (
                at is None or turn.ended <= at + desk.NEAR_S
            ):
                return True
    return False


def heard(found: World, turn: Turn) -> set[Address]:
    """Who has had this end, of all that lead the thread or have led it: they have read it, or the thread told them itself.
    Each at the address that they had then.

    Nobody else counts, wherever this is asked. A thread writes to others as well, on whichever machine, and its lead knows
    nothing of that."""
    lead = _leads(found, turn)
    return {who for who in (*found.read.get(turn.id, ()), *told(found, turn)) if found.now(who) in lead}  # fmt: skip


def silent(
    found: World, mine: Address, now: float, *, at_step: bool = False
) -> tuple[list[Turn], float]:
    """Those of them that have not said a word to it since then, the oldest first. And in how many seconds the next one
    counts, whose message may still be on its way. 0 if there is none."""
    # Whoever looks from outside has put it on the desk as stuck.
    stuck = {
        found.now(ask.sender): ask.when
        for ask in found.board.asks
        if ask.kind in _STUCK and not ask.over
    }
    new = [
        turn
        for turn in candidates(found, mine, now, at_step=at_step)
        if (at := stuck.get(found.now(turn.who))) is None
        or turn.run
        and not turn.began <= at <= turn.ended + desk.NEAR_S
    ]
    new = [turn for turn in new if not any(who_hears.same(found.board, who, mine) for who in told(found, turn))]  # fmt: skip
    left = {turn: turn.ended + (GRACE_S if turn.how in (ENDED, BROKEN_OFF) else LONG_S) - now for turn in new}  # fmt: skip
    soon = min((wait for wait in left.values() if wait > 0), default=0)
    new = [turn for turn in new if left[turn] <= 0]
    # The first T3 notification names only a title. It cannot prove receipt of an individual later run.
    if earlier := [turn.ended for turn in new if not turn.run]:
        brought = _brought(mine[1], min(earlier) - 60)
        new = [
            turn
            for turn in new
            if turn.run or not any(_same(turn.title, name) for name in brought)
        ]
    return sorted(new, key=lambda turn: (turn.ended, turn.id)), soon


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
    if turn.held:
        why = {
            "background": "background work remains",
            "provider": "held by the provider",
            "unproved": "run evidence missing or ambiguous",
        }[turn.held]
        failed = "failed, " if turn.how == ERROR else ""
        return f"{name}: {failed}{why} [{turn.who[1]}]"
    if turn.complete:
        note = (
            " (earlier receipt did not identify the run)"
            if earlier_receipt(found, turn)
            else ""
        )
        return f"{name}: {_how(turn, found)}, {since(now - turn.ended)} ago [{turn.id}]{note}"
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
