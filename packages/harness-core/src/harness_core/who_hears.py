"""Who hears of a thread now, and how.

Something has happened to a thread, or it has said something. Whoever leads it may have moved to another machine since, have
handed over their desk, be settled, be stopped by hand, wait for a person, or be the thread itself. Whoever has news asks here
instead of working it out, so there is one answer. `docs/desk.md` has it as a table, and each row of that is a test.

A move is the same person at another address. A take-over is another person: what the one before has read is new to them. If
nobody has given a thread its work, that is the owner. If it isn't known who did, that is not the same: then whoever leads now
where the thread works hears it.

All of it goes by what was read already, so a hook can ask for many threads at once. Only `fresh`, `wake` and `woken` look at
T3 or into the store."""

import time
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import desk, migration_view, threads
from harness_core.desk import NOBODY, Ask, Line, World
from harness_core.threads import Address

STEP: Final = "step"
"""They work, and read it between two steps. If they wait for a person, after the answer: T3 would take a message for it."""
WAKE: Final = "wake"
"""They rest. A message starts a turn, and only their own machine sends it."""
LATER: Final = "later"
"""Their own last turn has ended with an error. That is news of its own, for whoever leads them. If they don't go on within an
hour, those hear this too."""
OWNER: Final = "owner"
UNKNOWN: Final = "unknown"
"""Nobody can say right now how they are. It is asked again, and never left at that."""

SETTLED: Final = "settled"
DONE: Final = "done"
CANCELLED: Final = "cancelled"
FAILED: Final = "failed"
ITSELF: Final = "itself"
ROOM_S: Final = 120
"""The list of another machine that is so little younger than a move may not have the thread yet."""
HOUR_S: Final = 3600
"""So long somebody can be deaf, or a machine silent, before somebody else hears of it."""
OLD_S: Final = 86_400
"""Nobody's phone rings for what is older. It lies on the desk all the same."""
RINGS: Final = frozenset((*desk.KINDS, desk.STOPPED))
"""What the owner's phone is for. That an account is full is said by whoever looks after the accounts, and that a thread is
done can be seen in T3."""
AGAIN_S: Final = 600
"""After so long it is tried again to tell somebody who could not be told."""
ANSWER_S: Final = 15


class Hears(NamedTuple):
    # Nobody, if it is the owner.
    whom: Address | None
    how: str
    # For whoever hears it, or for whoever wants to know why it isn't somebody else.
    why: str
    # Who would have heard it before, and why they don't.
    passed: list[tuple[Address, str]]
    # So long after the news the owner hears it at the earliest.
    after: float = 0


# ---- Who it is ----------------------------------------------------------------------------------------------------------


@dataclass
class _Known:
    """What every question needs, put together once. A person goes by the address that they have now."""

    # Who leads in the place of whom, and since when.
    heirs: dict[Address, tuple[float, Address]] = field(
        default_factory=dict[Address, tuple[float, Address]]
    )
    # Under which addresses somebody was there before.
    olds: dict[Address, list[Address]] = field(
        default_factory=lambda: defaultdict[Address, list[Address]](list)
    )
    # Whom a thread has named itself, and who gave it its work.
    leads: dict[Address, Address] = field(default_factory=dict[Address, Address])
    # Direct leads, earlier named leads and successors. Escalation can only reach one of these.
    desks: set[Address] = field(default_factory=set[Address])
    # When it was heard first that somebody is there. A list from before doesn't have them.
    came: dict[Address, float] = field(default_factory=dict[Address, float])
    # The newest state of a line or a question that somebody has read by name.
    read: dict[str, float] = field(default_factory=dict[str, float])


def _now(world: World, address: Address) -> Address:
    """The same thread, wherever it is now."""
    return threads.follow(world.moves, address)


def _known(world: World) -> _Known:
    if world.known is not None:
        return cast(_Known, world.known)
    found = _Known()

    def there(who: Address, when: float) -> None:
        """Only this address counts, and the first time. A line that somebody writes now makes nobody new."""
        if when:
            found.came[who] = min(found.came.get(who, when), when)

    for old, new in world.moves.items():
        there(new, world.left.get(old, 0))
        if (now := _now(world, old)) != old:
            found.olds[now].append(old)
    for when, old, new in sorted(world.heirs):
        there(new, when)
        # Both sides may have moved, before or after it was said.
        old, new = _now(world, old), _now(world, new)
        if old != new:
            # Whoever leads again is nobody's predecessor any more.
            found.heirs.pop(new, None)
            found.heirs[old] = when, new
    for old, lead in world.led.items():
        now = _now(world, old)
        # After a move it may look as if a person had begun it.
        if found.leads.get(now, NOBODY) == NOBODY:
            found.leads[now] = lead
        there(lead, world.noted.get(old, 0))
    named: dict[Address, float] = {}
    gave = {who: _now(world, lead) for who, lead in found.leads.items()}
    # What was only seen of a thread names whoever was thought to lead it.
    said = [*world.lines, *(ask for ask in world.asks if ask.kind in desk.KINDS)]
    for one in said:
        now = _now(world, one.sender)
        # A note to another project still goes there, but cannot displace our own lead. Nor can a word to somebody whom they have
        # given work themselves: a lead who puts a piece off says it to its agent, and doesn't come under them by that.
        if one.lead != NOBODY and (now in found.heirs or gave.get(_now(world, one.lead)) != now):  # fmt: skip
            previous = found.leads.get(now, NOBODY)
            if _prefers(
                world, now, previous, one.lead, one.when >= named.get(now, one.when)
            ):
                named[now], found.leads[now] = one.when, one.lead
        there(one.lead, one.when)
    for what, mark in world.marks.items():
        name, _, by = what.partition(".")
        if by:
            found.read[name] = max(found.read.get(name, 0), mark.seen)
    found.desks.update(_now(world, lead) for lead in world.led.values())
    found.desks.update(_now(world, one.lead) for one in (*world.lines, *world.asks))
    found.desks.update(_now(world, new) for _, _, new in world.heirs)
    world.known = found
    return found


def _outside(world: World, sender: Address, to: Address) -> bool:
    """Only a known different project counts, and never whoever gave this thread its work: a lead can work somewhere else.
    Project titles may differ across machines."""
    to = _now(world, to)
    if to == _now(world, world.led.get(sender, NOBODY)):
        return False
    if world.repos.get(sender) and world.repos.get(to):
        return not _shares(world, sender, to)
    a, b = world.projects.get(sender), world.projects.get(to)
    return bool(a and b and a != b)


def _prefers(world: World, sender: Address, previous: Address, to: Address, newer: bool) -> bool:  # fmt: skip
    if previous == NOBODY or previous == to:
        return newer
    outside = _outside(world, sender, to)
    return newer if outside == _outside(world, sender, previous) else not outside


def default_lead(world: World, mine: Address, last: Address | None, began: Address | None) -> Address | None:  # fmt: skip
    """The next hand-in uses the same lead as the desk, even after a direct note to another project."""
    mine = _now(world, mine)
    lead = began or NOBODY
    for to in (_known(world).leads.get(mine), last):
        if to and to != NOBODY and _prefers(world, mine, lead, to, True):
            lead = to
    return lead if lead != NOBODY else None


def may_lead(world: World, mine: Address) -> bool:
    """Rule out unrelated threads before routing each line or finished turn. Only full routing can say yes."""
    return _now(world, mine) in _known(world).desks


def whose(world: World, x: Address, at: float | None = None) -> Address:
    """Where a thread is now, or who leads in its place.

    `at` is when something was begun or handed out, never when there was news of it. What was there before a hand-over goes to
    whoever took over, and what the one before begins afterwards stays with them. Without a time it always goes to whoever
    leads now. That is right for all that a thread says."""
    heirs = _known(world).heirs
    now = first = _now(world, x)
    seen = {now}
    while (then := heirs.get(now)) and (at is None or at <= then[0]):
        if then[1] in seen:
            return first
        seen.add(now := then[1])
    return now


def same(world: World, a: Address, b: Address) -> bool:
    """One thread before and after a move. Whoever has taken over is somebody else."""
    return _now(world, a) == _now(world, b)


def before(world: World, me: Address) -> list[Address]:
    """In whose place this thread leads now, with all the addresses that they ever had."""
    known, mine = _known(world), _now(world, me)
    theirs = [old for old in known.heirs if whose(world, old) == mine != old]
    return [one for old in theirs for one in (old, *known.olds.get(old, ()))]


def _above(world: World, who: Address, at: float | None) -> Address | None:
    """Whoever leads this one now. `NOBODY` if that is the owner, and None if it isn't known. If somebody has taken over from
    their own lead, it is whoever led that one. `at` belongs to the first of them. Whoever leads that one leads it now."""
    leads_ = _known(world).leads
    seen = {who}
    while (lead := leads_.get(who)) and lead != NOBODY:
        if (up := whose(world, lead, at)) not in seen:
            return up
        at = None
        if (who := _now(world, lead)) in seen:
            return NOBODY
        seen.add(who)
    return lead


def leads(world: World, x: Address, at: float | None = None) -> Address | None:
    """Whoever leads this thread now. None, if that is the owner or isn't known."""
    lead = _above(world, _now(world, x), at)
    return lead if lead != NOBODY else None


def not_known(world: World, x: Address) -> bool:
    """Whether nobody can say who gave this thread its work. That is not the same as nobody."""
    return _above(world, _now(world, x), None) is None


# ---- Who hears it -------------------------------------------------------------------------------------------------------


def _stands(world: World, who: Address, *, returning: bool = False) -> tuple[str, str]:
    """How somebody hears of something now, and why. If they don't at all, only the reason why not."""
    machine = who[0]
    if trouble := world.machines.get(machine, "it was never heard"):
        return UNKNOWN, f"Its machine can't say right now how it is: {trouble}"
    state = world.states.get(who)
    if state is None:
        came = _known(world).came.get(who, 0)
        room = 0 if machine == world.here else ROOM_S
        if came and world.listed.get(machine, world.at) < came + room:
            return UNKNOWN, "It is new there, and its machine hasn't said yet how it is"
        return "", SETTLED
    if state in threads.BY_HAND:
        return "", CANCELLED
    # A completed child can continue what it began. Its other final states
    # include failures and cancellations. A person settling it removes it from the list.
    if who in world.done and not (returning and state in ("completed", threads.WAITS)):
        return "", DONE
    if state in desk.WORKS or state == "queued":
        return STEP, "It works, and reads this between two steps"
    if state in threads.RESTS:
        return WAKE, "It rests, and a message wakes it"
    if state == "failed":
        return LATER, "Its own last turn ended with an error, so it hears this once it goes on"  # fmt: skip
    return UNKNOWN, f"This harness doesn't know what `{threads.one_line(state, 40)}` means"  # fmt: skip


def _shares(world: World, a: Address, b: Address) -> bool:
    """Whether two work in the same place: in one repository, or in the same project if the first one works in none."""
    if repos := {*world.repos.get(a, ())}:
        return not repos.isdisjoint(world.repos.get(b, ()))
    project = world.projects.get(a, "")
    return bool(project) and world.projects.get(b) == project


def _leads_there(world: World, x: Address, not_: Collection[Address], *, within: bool = False) -> Address | None:  # fmt: skip
    """Whoever leads now where this thread works: the last one who has taken over a desk and has open units there, or else
    whoever has the most, or else the last one who has taken over and works there, or else whoever leads most of those who
    work there: a desk is empty as soon as all of it is read. A lead may work somewhere else itself."""

    def fits(one: Address) -> bool:
        # Whoever is settled or was stopped by hand leads nothing.
        return one not in not_ and (not within or _shares(world, x, one)) and _stands(world, one)[0] != ""  # fmt: skip

    newest: dict[tuple[Address, str], Line] = {}
    for line in sorted(world.lines, key=lambda line: line.when):
        # An automatic report follows the lead. It is no evidence of who leads.
        if line.sender[1].startswith(desk.NOTICED):
            continue
        newest[_now(world, line.sender), line.unit] = line
    units: Counter[Address] = Counter()
    last: dict[Address, float] = {}
    for (sender, _), line in newest.items():
        if line.lead == NOBODY or world.mark(line.key).over >= line.at:
            continue
        lead = whose(world, line.lead)
        # Where somebody worked who is settled isn't known any more. Then it goes by their lead.
        if _shares(world, x, sender if sender in world.states else lead):
            units[lead] += 1
            last[lead] = max(last.get(lead, 0), line.when)
    heirs = [whose(world, new) for _, _, new in sorted(world.heirs, reverse=True)]
    found = [one for one in heirs if one in units]
    found += sorted(units, key=lambda one: (units[one], last[one]), reverse=True)
    found += [one for one in heirs if _shares(world, x, one)]
    if (one := next(filter(fits, found), None)) is not None:
        return one
    led = _known(world).leads.items()
    many = Counter(whose(world, lead) for who, lead in led if lead != NOBODY and who in world.states and _shares(world, x, who))  # fmt: skip
    return next(filter(fits, (one for one, _ in many.most_common())), None)


_NOT_KNOWN: Final = "Nobody knows who gave this thread its work"
YOU_LEAD: Final = "and you lead here"


def _up(world: World, who: Address | None, me: Address | None, waited: float) -> Hears:  # fmt: skip
    """The way up from here to the first one who can hear it."""
    unsure, seen, passed = "", set[Address](), list[tuple[Address, str]]()
    while who != NOBODY:
        if who is None:
            not_ = {*seen, *([me] if me else ())}
            place = me or (passed[-1][0] if passed else None)
            who = _leads_there(world, place, not_) if place else None
            if who is None:
                unsure = f"{_NOT_KNOWN}, and nobody leads there. "
                break
            unsure = f"{_NOT_KNOWN}, {YOU_LEAD}. "
        if who in seen:
            break
        seen.add(who)
        how, why = ("", ITSELF) if who == me else _stands(world, who)
        if how == LATER and min(waited, world.at - world.last.get(who, 0)) >= HOUR_S:
            how, why = "", FAILED
        if how:
            return Hears(who, how, f"{unsure}{why}", passed)
        passed.append((who, why))
        unsure = unsure and f"{_NOT_KNOWN}. "
        who = _above(world, who, None)
    by_hand = any(why == CANCELLED for _, why in passed)
    return Hears(
        None,
        OWNER,
        f"{unsure}Nobody else can hear it"
        if unsure or passed
        else "Nobody else leads it",
        passed,
        # They have stopped somebody on the way themselves.
        HOUR_S if by_hand else 0,
    )


def hears(world: World, lead: Address, at: float | None = None, x: Address | None = None, waited: float = 0) -> Hears:  # fmt: skip
    """Who hears of something that belongs to this lead, and how. `x` is the thread that it is about, if there is one: nobody
    hears news of themselves. `waited` is how long nobody has heard it yet."""
    me = _now(world, x) if x else None
    who = whose(world, lead, at) if lead != NOBODY else NOBODY
    return _up(world, who, me, waited)


def of(world: World, x: Address, at: float | None = None, waited: float = 0) -> Hears:  # fmt: skip
    """Who hears of this thread, and how."""
    me = _now(world, x)
    lead = _known(world).leads.get(me)
    if lead and lead != NOBODY:
        return hears(world, lead, at, me, waited)
    return _up(world, lead, me, waited)


def also(world: World, giver: Address, x: Address) -> bool:
    """Whether somebody who has given a thread work hears of it beside its lead. Only they themselves: nobody above them has
    asked for it. Not if they are the lead, or hear it in the lead's place."""
    who = whose(world, giver)
    return hears(world, giver, x=x).whom == who != of(world, x).whom


def news(world: World, one: Line | Ask) -> Hears:
    """Who hears of what lies on a desk, and how: whom it names, or else whoever leads the thread."""
    waited = world.at - one.when
    if one.lead == NOBODY:
        return of(world, one.sender, waited=waited)
    return hears(world, one.lead, x=one.sender, waited=waited)


def nobody_yet(world: World, one: Line | Ask) -> bool:
    """Whether a person should see it: no lead hears of it, or it can't wait and a lead could not be reached for an hour."""
    found = news(world, one)
    if not found.whom:
        return True
    late = isinstance(one, Ask) and one.kind in RINGS and world.at - one.when >= HOUR_S
    return late and found.how in (WAKE, UNKNOWN) and not has_read(world, one, found.whom)  # fmt: skip


def return_to(world: World, who: Address, waited: float = 0) -> Address:
    """An end belongs to its sender. Only a known lead can receive it in their place.
    A stale list or an unreadable machine is no evidence that the sender is gone."""
    who = _now(world, who)
    how, _ = _stands(world, who, returning=True)
    if (not how or how == LATER) and leads(world, who):
        found = of(world, who, waited=waited)
        if found.whom:
            return found.whom
        # A settled helper may have disappeared from its project's list.
        passed = [who, *(x for x, _ in found.passed)]
        for place in passed:
            if world.repos.get(place) or world.projects.get(place):
                return _leads_there(world, place, set(passed)) or who
    return who


def reach(world: World, x: Address, *, returning: bool = False) -> Hears:
    """How a thread itself hears of something. If it can't, that isn't known: T3 settles its own children once they are done,
    so nobody can say of one that is not there what has become of it."""
    who = _now(world, x)
    how, why = _stands(world, who, returning=returning)
    if how:
        return Hears(who, how, why, [])
    why = {
        SETTLED: "It isn't among the open threads of its machine",
        CANCELLED: "It was stopped by hand, and reads this once somebody lets it go on",
        DONE: "It has done its task, and a message would start a new one",
    }[why]
    return Hears(who, UNKNOWN, why, [])


def rings(world: World, found: Hears, kind: str, x: Address, age: float, waited: float | None = None) -> bool:  # fmt: skip
    """Whether this machine tells the owner on their phone now. `age` is how old the news is. `waited` is how long it has been
    tried to wake somebody or to know how they are, if that began later."""
    if kind not in RINGS or found.how in (STEP, LATER) or age >= OLD_S:
        return False
    # Only the machine of a lead knows that it can't be woken. All else is said by the machine of the thread.
    by = found.whom if found.how == WAKE and found.whom else _now(world, x)
    if found.how == OWNER:
        due = age >= found.after
    else:
        due = (age if waited is None else waited) >= HOUR_S
    return due and by[0] == world.here


def has_read(world: World, news: Line | Ask, whom: Address) -> bool:
    """Whether this person has read it, also before they moved."""
    known, who = _known(world), _now(world, whom)
    if any(
        world.mark(desk.read_by(news, one)).seen >= news.at
        for one in (who, *known.olds.get(who, ()))
    ):
        return True
    # A harness from before notes only that it was read. That was whoever it was said to.
    name = news.key if isinstance(news, Line) else news.id
    anybody = known.read.get(name, 0) < news.at <= world.mark(name).seen
    return anybody and same(world, news.lead, whom)


# ---- With T3 ------------------------------------------------------------------------------------------------------------


def fresh(world: World) -> bool:
    """Take the states of this machine anew from T3, which takes some 20 ms. The last look may be a minute old, and who rested
    then may wait for a person by now. False, if T3 can't say it."""
    here, now = world.here, time.time()
    look, world.fresh = threads.look(now), True
    if look is None or look.trouble or look.machine != here:
        world.machines[here] = look.trouble if look and look.trouble else "it has no T3"
        return False
    for table in (world.states, world.projects, world.last):
        for who in [who for who in table if who[0] == here]:
            del table[who]
    world.done = {who for who in world.done if who[0] != here}
    for one in look.threads:
        who = here, one.id
        world.states[who], world.projects[who] = one.state, one.project
        if one.finished:
            world.done.add(who)
        else:
            world.last[who] = one.last
    gone = {(here, old): to for old, (to, _) in look.moved.items()}
    world.moves |= gone
    # Whoever has taken over still leads.
    world.moved = {**gone, **world.moved}
    world.left |= {(here, old): when for old, when in look.left.items()}
    world.machines[here], world.listed[here], world.known = "", now, None
    return True


OURS: Final = "From the harness, not from your user."
"""So begins each message of the harness itself. After it comes what it is about, and no explanation: it lands in the conversation
of somebody who leads."""


def claim(state: Path, who: str, way: str, keys: Collection[str], now: float, *, at_step: bool = False) -> list[str]:  # fmt: skip
    """Those of these keys that this process is to tell somebody now. None, if another one is just doing it or it went wrong a
    moment ago. A step has its text ready. Count it as read in the same write, or a busy store between writes would
    leave a claim for a question nobody heard."""
    with desk.writing(state, desk.HOOK_S if at_step else 5) as db:
        ask = "SELECT what FROM desk_told WHERE thread = ?"
        told = {row[0] for row in db.execute(ask, (who,))}
        if not (new := [key for key in keys if f"{way}:{key}" not in told]):
            return []
        # Whoever has claimed it a moment ago may have read the clock after this one.
        mine = db.execute(
            """INSERT INTO desk_told VALUES(?1, ?2, ?3) ON CONFLICT(thread, what) DO UPDATE SET at = ?3
               WHERE abs(?3 - at) >= ?4""",
            (who, f"tried:{way}", now, AGAIN_S),
        )
        if not mine.rowcount:
            return []
        if at_step:
            desk.told(
                db, who, [f"{way}:{key}" for key in new], now, f"tried:{way}", new
            )
        return new


def claimed(state: Path, who: str, way: str, keys: Collection[str], now: float) -> None:
    """They have been told. The next thing need not wait for the pause after a failure."""
    desk.tell(state, who, [f"{way}:{key}" for key in keys], now, over=f"tried:{way}")


def _woke(key: str, whom: Address) -> str:
    """The mark that somebody has been woken for this. It goes along when they move."""
    return f"{desk.key('woke', key)}.{desk.key(*whom)[: desk.SHORT]}"


def _new(state: Path, world: World, whom: Address, keys: Collection[str]) -> list[str]:
    """For which of these somebody has not been woken yet, wherever they were then."""
    with migration_view.opened(desk.store(state)) as db:
        ask = "SELECT substr(what, 6) FROM desk_told WHERE thread = ? AND what GLOB 'woke:*'"
        told = {row[0] for row in db.execute(ask, (whom[1],))} if db else set[str]()
    olds = _known(world).olds.get(whom, ())
    return [
        key
        for key in keys
        if key not in told and not any(world.mark(_woke(key, x)).seen for x in olds)
    ]


def wake(state: Path, world: World, whom: Address, lines: Mapping[str, str], now: float, head: str = OURS, *, fresh_context: bool = False, returning: bool = False, check_reply: bool = False) -> bool | None:  # fmt: skip
    """Send somebody who rests one message with these lines, each under a key of its own. True if they have all of them.
    With `check_reply`, None means T3 may still record the message. Keep the attempt for the next look.

    Each key goes once to each person, so whoever takes over gets it as well. T3 is asked right before whether they still rest.
    Whether the news still holds is up to whoever has it: ask `fresh` first if it is about a thread of this machine. Only their
    own machine wakes them. If T3 doesn't take it, it is tried again after `AGAIN_S`."""
    if whom[0] != world.here or not lines:
        return False
    if not (new := _new(state, world, whom, lines)):
        return True
    if not fresh(world) or _stands(world, whom, returning=returning)[0] != WAKE:
        return False
    from harness_core import move_t3, move_there

    if not (new := claim(state, whom[1], "woke", new, now)):
        return False
    asks = True
    with suppress(move_there.No):
        # Also a question from long ago. This would be its answer, in the name of a person. So it is the last thing before
        # the message: to claim it can take seconds.
        asks = move_there.asks(whom[1])
    if asks:
        return False
    # Several can have one text for all of them.
    text = "\n".join([head, *dict.fromkeys(lines[key] for key in new)])
    try:
        flags = ("--fresh",) if fresh_context else ()
        move_t3.t3("thread", "send", *flags, whom[1], "-", text=text, seconds=ANSWER_S)
    except move_t3.Busy:
        return False
    except move_t3.Changed:
        if not check_reply:
            return False
        # A command result bears its own ID. T3 may have accepted it but lost the reply.
        from harness_core import kept_messages

        came = kept_messages.direct(world.here, whom[1], now - desk.NEAR_S)
        if not any(message == text for _, message, _ in came):
            return None
    claimed(state, whom[1], "woke", new, now)
    desk.note(state, [_woke(key, whom) for key in new], now)
    # They may move at any moment, and the other machine must not wake them again.
    desk.spread(state, now)
    return True


def woken(state: Path, whom: Address) -> float:
    """When this one was woken last, for whatever it was. 0 if never."""
    with migration_view.opened(desk.store(state)) as db:
        ask = "SELECT max(at) FROM desk_told WHERE thread = ? AND what GLOB 'woke:*'"
        return (db.execute(ask, (whom[1],)).fetchone()[0] or 0.0) if db else 0.0


# ---- What the harness has to say itself ------------------------------------------------------------------------------


def _of_part(world: World, mine: Address, about: str, repos: Collection[str] = ()) -> Address | None:  # fmt: skip
    """Whoever leads this part of the harness (`desk.PARTS`), or else whoever leads the whole harness. If it is about the work in
    some repositories, whoever leads there comes first."""
    if repos:
        world.repos[mine] = repos
        if whom := _leads_there(world, mine, {mine}):
            return whom
        del world.repos[mine]
    # Nobody has given this matter its work, and it belongs to this project.
    world.projects[mine] = "agent-harness"
    if about and whose(world, part := (desk.PART, about)) != part:
        return hears(world, part, x=mine).whom
    # A previous warning names its recipient, not a permanent lead. Even the first
    # candidate must work here, including a successor with one open note from here.
    whom = _leads_there(world, mine, {mine}, within=True)
    seen = set[Address]()
    # Whoever was found by the units on their desk may lead only one part. The whole is led by whoever leads them.
    while whom and whom not in seen and (up := leads(world, whom)):
        if not _shares(world, mine, up) or not _stands(world, up)[0]:
            break
        seen.add(whom)
        whom = up
    return whom


def leads_part(
    state: Path, about: str, *, world: World | None = None
) -> Address | None:
    here = world.here if world else threads.machine()
    return (
        _of_part(world or desk.world(state, here), (here, "harness"), about)
        if here
        else None
    )


def matter(state: Path, part: str, unit: str, why: str, *, about: str = "", kind: str = desk.STUCK, folder: Path | None = None) -> bool:  # fmt: skip
    """One matter of a ``part`` of the harness, on the desk of whoever leads the harness, what it is ``about`` or the project in
    this ``folder``, as something that can't wait. The same text stays one, and an empty one says that it is over. Without T3, or if nobody leads it, nobody hears it
    here, and it is False."""
    if not (here := threads.machine()):
        return False
    now, mine = time.time(), (here, part)
    world = desk.world(state, here)
    old = [one for one in world.asks if one.sender == mine and not one.over]
    if not why and not old:
        return True
    # In the home folder lie all projects, so that says nothing.
    repos = desk.works_in(folder) if why and folder and folder != Path.home() else ()
    whom = _of_part(world, mine, about, repos) if why else None
    if why and not whom:
        return False
    if len(old) == 1 and old[0].text == why and world.now(old[0].lead) == whom:
        return True
    with desk.writing(state) as db:
        db.executemany("UPDATE desk_asks SET over = ? WHERE id = ?", [(now, one.id) for one in old])  # fmt: skip
    if whom:
        desk.say(state, mine, whom, unit, now, asks={kind: (why, "")})
    desk.spread(state, now)
    return True
