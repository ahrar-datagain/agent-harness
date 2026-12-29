"""A thread that somebody has begun says itself that its turn has ended, and whoever began it hears that by themselves.

T3 tells of a thread that was launched how its first turn ended, and nothing after that. In 33 hours 40 threads had come to
rest without a word to their lead, one of them for eleven hours, and the lead found out by looking.

Each provider calls a hook when a turn ends, also when T3 is silent or gone. That one knows more than T3: the last words, a
command that still runs in the background, and that an account is empty. Where no hook has said anything, what T3 has
written down counts, a while later.

**Whoever has said something is not told on.** A silent order can interrupt the responsible desk once, and a new
failure can interrupt it again. Each run stays available to read individually."""

import itertools
import json
import re
import sqlite3
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, NamedTuple

from harness_core import (
    desk,
    handed,
    neighbours,
    readings,
    t3_runs,
    threads,
    who_hears,
    words,
)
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
        ("thread_id", "message_id", "role", "updated_at", "payload_json"), "TEXT"
    )  # fmt: skip
}
_INDEXES: Final = {
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id")
}
_CAME: Final = f"""
    SELECT m.updated_at, coalesce(json_extract(m.payload_json, '$.linkedSender.threadId'), json_extract(m.payload_json, '$.senderThreadId')) sender,
           CASE json_extract(m.payload_json, '$.creationSource') WHEN 'server' THEN json_extract(m.payload_json, '$.text') END told
      FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
     WHERE m.thread_id = ? AND m.role = 'user' AND m.updated_at >= ? AND json_valid(m.payload_json)
       AND coalesce(sender, told) IS NOT NULL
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
    SELECT r.thread_id, r.run_id, r.requested_at, {threads.started("r")}, r.completed_at, r.status,
           CASE WHEN json_valid(r.payload_json) THEN json_extract(r.payload_json, '$.userMessageId') END
      FROM json_each(?1) k CROSS JOIN {_RUNS} r INDEXED BY {_RUN_INDEX}
     WHERE r.thread_id = k.value AND r.ordinal > coalesce((
           SELECT x.ordinal FROM {_RUNS} x INDEXED BY {_RUN_INDEX}
            WHERE x.thread_id = k.value AND x.completed_at < ?2 ORDER BY x.ordinal DESC LIMIT 1), -1)
       AND {threads.began("r")}
     ORDER BY r.thread_id, r.ordinal
"""
_SENT: Final = f"""
    SELECT m.thread_id, m.updated_at, json_extract(m.payload_json, '$.senderThreadId'),
           json_extract(m.payload_json, '$.linkedSender.environmentId'), json_extract(m.payload_json, '$.linkedSender.threadId'),
           m.message_id, {words.TYPED}, json_extract(m.payload_json, '$.runId')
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
    bound: list[_Hook],
    unknown: list[_Hook],
    began: float,
    ended: float,
    how: str,
    *,
    running: bool = False,
) -> tuple[str, float, str, str]:
    """Only a pair of hooks bound to this run can supply its words. Ambiguity can delay it, never clear a hold."""
    first = bisect_left(unknown, began, key=lambda hook: hook.ended)
    # Until T3 records an end, even a later unbound hold may be for this run.
    last = (
        len(unknown)
        if running
        else bisect_right(unknown, ended, key=lambda hook: hook.ended)
    )
    for hook in unknown[first:last]:
        if hook.behind or hook.how not in (ENDED, how):
            return how, ended, "", "unproved"
    matching = [hook for hook in bound if began <= hook.began <= hook.ended <= ended]
    if not matching:
        return how, ended, "", ""
    for hook in matching:
        if hook.how in (BROKEN_OFF, LIMIT, SIGNED_OUT):
            return how or hook.how, hook.ended, "", "provider"
    if matching[-1].behind:
        return how, ended, "", "background"
    # The first clean end is stable across duplicate calls. A new completion releases an earlier background hold.
    clean = [hook for hook in matching if not hook.behind]
    end = clean[0]
    if any(hook.how != end.how or hook.said != end.said for hook in clean):
        return how, ended, "", "unproved"
    if end.how == ERROR and how != ERROR and not running:
        return ERROR, end.ended, end.said, "unproved"
    if how == ERROR and end.how == ENDED:
        # The failure is real, but the earlier clean hook cannot date it
        # or supply its text. Its receipt may predate this correction.
        return ERROR, ended, "", ""
    return how or end.how, end.ended, end.said if not how or how == end.how else "", ""


def _of_its_piece(board: desk.World, me: Address, sender: Address) -> bool:
    """Whether a message comes from whoever leads this thread or is above that one, or from a helper of its own."""
    return who_hears.above(board, sender, me) or who_hears.above(board, me, sender)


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
        functions=("json_extract", "json_valid", "coalesce", "glob"),
    ) as db:
        runs = db.execute(_HISTORY, args).fetchall()
        messages = db.execute(_SENT, args).fetchall()

    wrote: dict[str, list[float]] = defaultdict(list)
    by: dict[str, Address] = {}
    ordered: set[str] = set()
    strays: dict[str, list[float]] = defaultdict(list)
    begun = {row[1] for row in runs}
    for name, at, local, machine, linked, message, typed, into in messages:
        sender = (machine, linked) if linked else (here, local)
        if typed:
            by[message] = desk.NOBODY
        if not all(isinstance(part, str) and part for part in sender):
            continue
        by[message] = sender
        lead = who_hears.leads(board, (here, name))
        if sender == launch[name] or who_hears.whose(board, sender) == lead:
            wrote[name].append(_time(at))
            if into in begun:
                ordered.add(into)
            else:
                strays[name].append(_time(at))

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
    active = Counter(row[0] for row in runs if row[5] == "running")
    for name, run, request, start, end, status, message in runs:
        one = recent[name]
        key = name, desk.key(run, request)
        missing.discard(key)
        requested, began, ended = map(_time, (request, start, end))
        running = status == "running"
        if running:
            if (
                active[name] != 1
                or one.state != "running"
                or not began
                or one.began != began
                or not (bound := hooks.get(key))
                or one.last > bound[-1].ended + LATER_S
            ):
                continue
            ended = bound[-1].ended
        elif status not in ("completed", "failed") or ended and ended < cutoff:
            continue
        if one.began and began > one.began:
            continue
        if began == one.began:
            seen.add(name)
        held, words = "", ""
        how = ERROR if status == "failed" else ""
        if not run or not 0 < requested <= began <= ended:
            held = "unproved"
        else:
            how, ended, words, held = _evidence(
                hooks.get(key, []),
                hooks.get((name, ""), []),
                began,
                ended,
                how,
                running=running,
            )
            if running and not how and not held:
                held = "unproved"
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
                other=message in by
                and run not in ordered
                and not any(requested <= at <= ended for at in strays[name])
                and by[message] != launch[name]
                and not _of_its_piece(board, (here, name), by[message]),
            )
        )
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


_TOLD: Final = re.compile(r"""^Delegated task "(.+?)" \[\w+\](?: in child thread (\S+))?|^The thread you launched, .+ threadId ([^\s.]+)""", re.M)  # fmt: skip
"""How T3 words that a helper has ended, and what it said. One message can bring several of them."""


class _Came(NamedTuple):
    """What a thread has got since then: from which thread, or T3's own word on one, by its ID or else only by its title."""

    at: float
    thread: str
    title: str = ""
    by_t3: bool = False


def _came(thread: str, since_: float) -> list[_Came]:
    begin = datetime.fromtimestamp(since_, UTC).isoformat()[:19]
    with (
        suppress(OSError, sqlite3.Error, HarnessError),
        t3_runs.table_reader(
            _COLUMNS, _INDEXES, functions=("json_extract", "json_valid", "coalesce")
        ) as db,  # fmt: skip
    ):
        found: list[_Came] = []
        for at, sender, told_ in db.execute(_CAME, (thread, begin)):
            if not told_:
                found.append(_Came(_time(at), str(sender)))
            for title, child, launched in _TOLD.findall(told_ or ""):
                name = threads.one_line(title, LOOKED_AT)
                found.append(_Came(_time(at), child or launched, name, True))
        return found
    return []


def _has_come(came: Iterable[_Came], turn: Turn, who: Address) -> bool:
    """Whether the helper has written during this turn or later, or T3 has brought what the turn said. T3 can write its word a little before
    the hook, but never before the order."""
    began = max(turn.began, turn.wrote) or turn.ended - threads.HEARD_S
    return any(
        one.at >= max(began, turn.ended - 60 if one.by_t3 else 0)
        and (
            one.thread in (turn.who[1], who[1])
            or not one.thread
            and _same(turn.title, one.title)
        )  # fmt: skip
        for one in came
    )


def _same(title: str, brought: str) -> bool:
    """Whether T3 means this thread. It cuts a long title, and so does the list."""
    short = brought.rstrip(".…")
    if short != brought and len(short) >= 8:
        return title.startswith(short)
    return title == threads.one_line(brought)


def problem(turn: Turn) -> bool:
    """A provider can have reported the hold before there is a run record."""
    return bool(turn.held or turn.how in (ERROR, LIMIT, SIGNED_OUT))


def nobodys(turn: Turn) -> bool:
    """Whether its lead waits for nothing from this turn: another agent or a person began it with a message of their own. That it failed
    they hear all the same."""
    return turn.other and not problem(turn)


def _current(found: World, turn: Turn) -> bool:
    """Both a hold and an end need a fresh source and the original launch."""
    board, who = found.board, turn.who
    return (
        not board.machines.get(who[0], "unknown")
        and who[0] not in board.unseen
        and who not in board.done
        and who not in board.moving
        and who not in board.queue_held
        and found.now(who) == who
        and (not turn.launch or board.led.get(who) == turn.launch)
    )


def proven(found: World, turn: Turn) -> bool:
    """A historical observation stays readable. Only fresh, consistent evidence permits delivery."""
    if turn.held or not turn.complete or not _current(found, turn):
        return False
    board, who = found.board, turn.who
    if not turn.launch:
        # The previous reader had no run evidence for automatically settled helpers.
        return board.states.get(who) in (
            "completed",
            "failed",
            *threads.BY_HAND,
        ) and turn.how not in (LIMIT, SIGNED_OUT)
    state = board.states.get(who, board.rested.get(who))
    return bool(
        turn.run
        and board.began.get(who, 0) >= turn.began - desk.NEAR_S
        and turn.how not in (BROKEN_OFF, LIMIT, SIGNED_OUT)
        and (
            state in ("completed", "failed")
            or (
                state == "running"
                and turn.how in (ENDED, ERROR)
                and turn.began == board.began.get(who)
                and board.last.get(who, 0) <= turn.ended + LATER_S
            )
        )
    )


def backfill(found: World, turn: Turn, now: float) -> bool:
    """Both clocks exclude earlier ends, even when a relay could only keep the last message."""
    return turn.history or (
        turn.complete and turn.ended <= found.noted.get(handed.OUTCOMES, now)
    )


def _replies(found: World) -> dict[Address, list[tuple[float, Address]]]:
    board = found.board
    if found.replies is None:
        replies: dict[Address, list[tuple[float, Address]]] = defaultdict(list)
        for (to, sender), when in board.heard.items():
            replies[found.now(sender)].append((when, (board.here, to)))
        asks = (ask for ask in board.asks if ask.kind in desk.KINDS)
        for when, sender, to in board.spoke:
            replies[found.now(sender)].append((when, who_hears.whose(board, to)))
        for one in (*board.lines, *asks):
            to = one.original or one.lead
            recipient = (
                found.now(to)
                if one.route == desk.ONCE
                else who_hears.whose(board, one.lead)
            )
            replies[found.now(one.sender)].append((one.when, recipient))
        found.replies = {who: sorted(items) for who, items in replies.items()}
    return found.replies


def told(found: World, turn: Turn) -> set[Address]:
    """Only a report for this run to the actual recipient counts as that run's answer."""
    items = _replies(found).get(found.now(turn.who), [])
    if not items:
        return set()
    start = max(turn.began, turn.wrote) or turn.ended - threads.HEARD_S
    first = bisect_left(items, start, key=lambda item: item[0])
    last = (
        bisect_right(items, turn.ended, key=lambda item: item[0])
        if turn.run
        else len(items)
    )
    return {to for _, to in items[first:last]}


type Order = tuple[Address, Address, float, Address]


class History(NamedTuple):
    pending: list[Turn]
    problems: list[tuple[str, Turn]]
    ordinary: list[tuple[str, Turn]]
    announced: set[Order]
    reported: dict[Order, float]


def history(found: World) -> History:
    """Index a snapshot once. A later report can explain an older failure only
    if it belongs to a proved, successful, non-overlapping run of that order.
    Neither that explanation nor a count implies an individual read."""
    if found.history is not None:
        return found.history
    result = History([], [], [], set(), {})
    replies = _replies(found)
    for turn in found.turns:
        if not turn.complete:
            if not turn.held:
                result.pending.append(turn)
            continue
        key = turn.id
        (result.problems if problem(turn) else result.ordinary).append((key, turn))
        if not turn.run or not turn.launch or not turn.message:
            continue
        order = turn.who, turn.launch, turn.message
        actors = (*found.read.get(key, ()), *found.read.get("notice:" + key, ()))
        if (
            actors
            and not turn.history
            and turn.ended > found.noted.get(handed.OUTCOMES, 0)
            and not earlier_receipt(found, turn)
        ):
            result.announced.update((*order, found.now(actor)) for actor in actors)
        if turn.who in replies and turn.how in ("", ENDED) and proven(found, turn):
            for actor in told(found, turn):
                who = (*order, found.now(actor))
                result.reported[who] = max(result.reported.get(who, 0), turn.began)
    for group in (result.problems, result.ordinary):
        group.sort(key=lambda item: (item[1].ended, item[0]))
    found.history = result
    return result


def explained(found: World, turn: Turn, mine: Address) -> bool:
    """Another silent answer is available at a step. A new failure is independent."""
    if not turn.launch or not turn.run or not turn.message:
        return False
    order = turn.who, turn.launch, turn.message, mine
    known = history(found)
    return known.reported.get(order, 0) > turn.ended or (
        turn.how != ERROR and order in known.announced
    )


def _inspection(found: World, turn: Turn) -> bool:
    """A hook without a certain run can justify a pointer, never a wake or a read."""
    return (
        _current(found, turn)
        and (not turn.run or bool(turn.held))
        and turn.held != "background"
        and (
            turn.held == "provider"
            or turn.how in (LIMIT, SIGNED_OUT, BROKEN_OFF, ERROR, ENDED)
        )
        and found.board.states.get(turn.who, found.board.rested.get(turn.who))
        in ("running", "failed", "completed", *threads.BY_HAND)
    )


def inspection_key(turn: Turn) -> str:
    # If the hold clears, this key must not hide the now-proved end.
    return f"notice:check:{turn.how}:{turn.id}"


def shown(found: World, turn: Turn, *, count: bool = False) -> list[str]:
    """Keep the same receipt and record which provisional clean result
    it covered. T3 can later backdate a failure to the hook's own time."""
    keys = [("notice:" if count else "") + turn.id]
    if (
        turn.run
        and turn.how == ENDED
        and found.board.states.get(turn.who) == "running"
        and proven(found, turn)
    ):
        keys.append(inspection_key(turn))
    return keys


def _before_failure(found: World, turn: Turn, actor: Address, key: str) -> bool:
    at = found.received.get((key, actor))
    return (
        at is None
        or turn.ended >= at
        or found.received.get((f"notice:check:{ENDED}:{turn.id}", actor)) == at
    )


def read_result(found: World, turn: Turn, mine: Address) -> bool:
    """An earlier holder can look back at their own result. A reused
    message key alone must not reveal a subsequent answer to them."""
    if turn.run and turn.how != ERROR:
        return found.has_read(turn.id, mine)
    key = turn.id
    return any(
        found.now(actor) == mine
        and (when := found.received.get((key, actor))) is not None
        and turn.complete
        and (
            not _before_failure(found, turn, actor, key)
            if turn.how == ERROR
            else turn.ended <= when + desk.NEAR_S
        )
        for actor in found.read.get(key, ())
    )


def uncertain_failure(found: World, turn: Turn) -> bool:
    """A receipt for the clean hook or a stripped view cannot acknowledge
    a later failure. A tie or an unclocked peer warrants inspection only."""
    if turn.how != ERROR:
        return False
    for key in (turn.id, "notice:" + turn.id):
        if actors := found.read.get(key):
            earlier = {
                found.now(actor)
                for actor in actors
                if _before_failure(found, turn, actor, key)
            }
            if earlier and not earlier.isdisjoint(_leads(found, turn)):
                return True
    return False


def candidates(
    found: World,
    mine: Address,
    now: float,
    group: list[tuple[str, Turn]],
    *,
    at_step: bool,
) -> Iterator[Turn]:
    """Oldest first within each queue. Skip acknowledged work before paging."""
    since_ = now - handed.OLD_S
    for key, turn in group:
        if nobodys(turn):
            continue
        if not (at_step and problem(turn)) and turn.ended <= since_:
            continue
        if not at_step and (turn.ended <= found.since or backfill(found, turn, now)):
            continue
        check = uncertain_failure(found, turn)
        if not check and (
            found.has_read(key, mine) or found.has_read("notice:" + key, mine)
        ):
            continue
        if check or not proven(found, turn):
            if (
                not at_step
                or not (check and proven(found, turn) or _inspection(found, turn))
                or found.has_read(inspection_key(turn), mine)
            ):
                continue
        if not at_step and explained(found, turn, mine):
            continue
        if found.tells(turn, mine):
            yield turn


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


def legacy_receipts(found: World, turn: Turn) -> Iterator[tuple[str, Address]]:
    """An old relay can deliver just the last-message view before the complete part arrives.

    Neither a count nor an individual line identifies a run. Never manufacture a run receipt
    from either. A later end on a known clock is independent. A relayed receipt without a clock
    leaves the question open.
    """
    if not found.read:
        return
    keys = turn.legacy_keys() if turn.run else {turn.id, "notice:" + turn.id}
    for key in keys:
        if not (read := found.read.get(key)):
            continue
        leads = _leads(found, turn)
        for actor in read:
            at = found.received.get((key, actor))
            if found.now(actor) in leads and (
                not turn.run or at is None or turn.ended <= at + desk.NEAR_S
            ):
                yield key, actor


def earlier_receipt(found: World, turn: Turn) -> bool:
    if turn.run:
        return any(legacy_receipts(found, turn))
    return any(key.startswith("notice:") for key, _ in legacy_receipts(found, turn))


def heard(found: World, turn: Turn) -> set[Address]:
    """Who has had this end, of all that lead the thread or have led it: they have read it, or the thread told them itself.
    Each at the address that they had then.

    Nobody else counts, wherever this is asked. A thread writes to others as well, on whichever machine, and its lead knows
    nothing of that."""
    actors = (*found.read.get(turn.id, ()), *told(found, turn))
    if not actors:
        return set()
    lead = _leads(found, turn)
    return {who for who in actors if found.now(who) in lead}


def silent(
    found: World, mine: Address, now: float, *, at_step: bool = False
) -> tuple[list[Turn], list[Turn], float]:
    """Those of them that have not said a word to it since then, the oldest first, and those whose word has come as a message. And in how
    many seconds the next one counts, whose message may still be on its way. 0 if there is none."""
    stuck = {
        found.now(ask.sender): ask.when
        for ask in found.board.asks
        if ask.kind in _STUCK and not ask.over
    }
    if not found.turns or not who_hears.may_lead(found.board, mine):
        return [], [], 0.0
    known = history(found)
    soon = 0.0
    came: list[_Came] | None = None
    brought: list[Turn] = []

    def ready(group: list[tuple[str, Turn]]) -> Iterator[Turn]:
        nonlocal soon, came
        for turn in candidates(found, mine, now, group, at_step=at_step):
            at = stuck.get(found.now(turn.who))
            if at is not None and (
                not turn.run or turn.began <= at <= turn.ended + desk.NEAR_S
            ):
                continue
            if not uncertain_failure(found, turn) and any(
                who_hears.same(found.board, who, mine) for who in told(found, turn)
            ):
                continue
            wait = (
                turn.ended
                + (GRACE_S if turn.how in (ENDED, BROKEN_OFF) else LONG_S)
                - now
            )
            if wait > 0:
                soon = min(soon or wait, wait)
                continue
            if not at_step and (
                by_hand(turn, found)
                or heard(found, turn)
                or earlier_receipt(found, turn)
            ):
                continue
            if not problem(turn):
                if came is None:
                    came = _came(mine[1], now - 2 * handed.OLD_S)
                if _has_come(came, turn, found.now(turn.who)):
                    brought.append(turn)
                    continue
            yield turn

    problems = ready(known.problems)
    new = list(itertools.islice(problems, handed.MOST - handed.SHOWN))
    new.extend(itertools.islice(ready(known.ordinary), handed.MOST - len(new)))
    new.extend(itertools.islice(problems, handed.MOST - len(new)))
    return new, brought, soon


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


def pointer(turns: list[Turn], found: World) -> str:
    """Name the affected work even if all a relay kept was the message ID."""
    failed = [turn for turn in turns if turn.how == ERROR]
    first = (failed or turns)[0]
    _, name = _where(first, found)
    count = len(turns)
    how = f", {len(failed)} failed" if failed else ""
    return f"{count} result{'s' if count != 1 else ''}{how} ({name} [{first.id}]). See `harness handed --recent`."


def reason(turn: Turn) -> str:
    """Keep the provider reason when known, including before T3 confirms the end."""
    if not turn.held or turn.how in (LIMIT, SIGNED_OUT, BROKEN_OFF):
        return HOW[turn.how]
    why = {
        "background": "background work remains",
        "provider": "held by the provider",
        "unproved": "run evidence missing or ambiguous",
    }[turn.held]
    return "failed, " + why if turn.how == ERROR else why


def stands(turn: Turn, found: World, now: float) -> str:
    """For the list. What nobody knows is never called working."""
    who, name = _where(turn, found)
    wrote = f", you wrote {since(now - turn.wrote)} ago" if turn.wrote else ""
    quiet = now - found.heard.get(who[0], 0)
    if turn.held:
        return f"{name}: {reason(turn)} [{turn.who[1]}] [{turn.id}]"
    if turn.complete:
        note = (
            " (earlier receipt did not identify the run)"
            if earlier_receipt(found, turn)
            else " (earlier receipt may predate the failure)"
            if uncertain_failure(found, turn)
            else " (nobody of its piece began that one)"
            if nobodys(turn)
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
