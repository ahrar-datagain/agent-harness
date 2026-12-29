"""What a ticket should say of the work on it, in plain words, out of what the agents have said and done anyway.

Everything here is worked out from the facts it is given, and asks nobody. The same facts give the same words, so a ticket is
written again only when something has happened. No model has a part in it: a sentence of an agent is taken as it stands, or left out if
a person would have to know our tools to understand it. Then the ticket still says how far the work is, in words of its own."""

import re
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from functools import lru_cache
from typing import Final, NamedTuple

from harness_core import (
    colophon_tickets,
    desk,
    move_t3,
    neighbours_list,
    readings,
    threads,
    words,
)
from harness_core.neighbours import Row
from harness_core.threads import Address

WORK, WAITS, READ, BACK, GOOD, LIVE = "work", "waits", "read", "back", "good", "live"
STANDS: Final = "stands"
"""It neither works nor has it said that it is finished."""
WANTED: Final = "wanted"
MARKED: Final = "marked"
"""It is to get an agent and has none, so it stays where the person has put it."""
ELSEWHERE: Final = "elsewhere"
"""Its agent works on another ticket by now."""
FIELDS: Final = ("update", "completed", "in_progress", "blockers", "next_action")
"""The fields of a ticket in which the program writes. What it is for and why it was decided so are people's alone."""
QUIET_S: Final = 600
"""Between two turns an agent rests for some seconds or minutes. Only after so long it stands still."""
_WORDS: Final = 600
"""So much of what an agent has said stands on a ticket. The rest is in its conversation."""
_TITLE: Final = 240


_INNER: Final = re.compile(
    r"""(?x)
      \b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}\b    # the number of a commit
    | `[^`]*`                                                # a command or a name in the code
    | (?<![\w/])(?:~|\.{1,2})?/[\w.@-]+                      # a place on a machine
    | \b[\w.@-]+/[\w.@-]+/[\w./@-]*                          # the same without its beginning
    | \b[\w-]+/[\w-]*-[\w-]+\b                               # a branch
    | \b[\w-]+\.(?:py|md|json|toml|yaml|yml|sh|ts|tsx|js|jsx|css|html|sql|sqlite3?|txt|lock|log|service)\b
    | \bhttps?://\S+
    | (?<!\w)--?[a-z][\w-]+                                  # an option of a command
    | \b\w+_\w+\b | \b\w+\(\) | \b[a-z]+[A-Z]\w*\b           # names in the code
    | \b(?:commits?|committed|branch(?:es)?|merge[sd]?|merging|rebased?|worktrees?|checkouts?|cherry-pick(?:ed)?|HEAD|SHA|diffs?
        |ruff|pyright|pytest|mypy|lint|stderr|stdout|PIECE|land-check|verify-changed|hand-in|steer(?:ed)?|sqlite|regex|ssh|sudo
        |systemd|daemon|cron|env|repo|refs?|CPU|in\ the\ file)\b
    """
)
_ASIDE: Final = re.compile(r"\s*\([^()]*\)")
_ENDS: Final = re.compile(r"(?<=[.!?;])\s+(?=[A-Z0-9\"'“‘])|\s+·\s+")
_LINK_LAST: Final = re.compile(r"[\s:,]*(?:\b(?:at|see|here|under)\b)?[\s:]*https?://\S+[\s.,;)]*$", re.I)  # fmt: skip
"""A sentence that ends with a link says enough without it. The page itself stands among what came out."""
_YOU: Final = re.compile(r"\b(?:you|your|yours|you're)\b", re.I)
"""At the desk an agent speaks to whoever leads it, and not to whoever reads the ticket."""


def plain(text: str, hide: Collection[str] = (), of: Collection[str] = (), most: int = _WORDS) -> str:  # fmt: skip
    """The sentences of a text that somebody understands who has never seen our tools. `hide` are names that mean nothing to them,
    such as those of our machines and of other pieces. `of` are the names of this very piece, with which a text often begins.
    What only the brackets say can go, and the sentence stays."""
    return _plain(text, frozenset(hide), frozenset(of), most)


@lru_cache(maxsize=4096)
def _plain(text: str, hide: frozenset[str], of: frozenset[str], most: int) -> str:
    """The same. All tickets are gone through every minute, and nearly all their sentences are those of the minute before."""
    text = " ".join(text.split())
    text = _ASIDE.sub(lambda one: "" if _inner(one[0], hide) else one[0], text)
    kept: list[str] = []
    for one in _ENDS.split(text):
        one = _begins(_LINK_LAST.sub("", one.strip()), of)
        if len(one) < 3 or not re.search(r"[A-Za-z]{2}", one) or _inner(one, hide) or _YOU.search(one):  # fmt: skip
            continue
        if sum(map(len, kept)) + len(kept) + len(one) > most:
            if not kept:
                kept.append(one[: most - 1].rsplit(" ", 1)[0] + "…")
            break
        kept.append(one[0].upper() + one[1:])
    return " ".join(one if one[-1] in ".!?…;:" else f"{one}." for one in kept)


def _inner(text: str, hide: Collection[str]) -> bool:
    return bool(_INNER.search(text)) or any(name in text and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) for name in hide if name)  # fmt: skip


def _begins(text: str, of: Collection[str]) -> str:
    """`TICKETS: it works` and `ABC-1 is ready: it works` say `it works` on the ticket of that piece."""
    names = "|".join(sorted(map(re.escape, filter(None, of)), key=len, reverse=True))
    if not names:
        return text
    return re.sub(rf"^(?:(?:{names})\b[\s·,()]*)+(?:is |are )?(?:ready|finished|done)?\s*[:.,·-]\s*", "", text)  # fmt: skip


def clock(at: float) -> str:
    """By the clock of the person, wherever this runs."""
    when = datetime.fromtimestamp(at, UTC).astimezone(words.zone())
    return f"{when.day} {when:%b, %H:%M}"


class Who(NamedTuple):
    """Somebody who works on the ticket. `state` is empty once the thread is no longer among the open ones."""

    address: Address
    name: str
    since: float
    state: str
    last: float
    stopped: float = 0
    """When somebody has stopped it, or 0."""
    by: str = ""
    """Who that was, at the beginning of a sentence."""
    why: str = ""
    """What they have written."""
    along: bool = False
    """Whether it rests because the agents of its project were all stopped."""
    until: float = 0
    """When it wakes, if somebody has put it to sleep."""


class Said(NamedTuple):
    """Something that somebody else has said about a piece of work: whoever leads it, or whoever has stopped all of them."""

    when: float
    text: str


class Facts(NamedTuple):
    """All that is known of the work on one ticket. `handed` is the last hand-in, `said` the last thing said without one since, and
    `read` all readings of it, the first one first. `pages` are the links to what was published for it, and when. `lead` is the
    last word of its lead about it, if nothing was done here since, and `pause` since when all agents of its project are
    stopped. `unseen` is whether a machine can't say right now how its threads are, for instance while its T3 begins again. Then
    none of them is closed."""

    key: str
    who: Sequence[Who]
    said: desk.Line | None = None
    handed: desk.Line | None = None
    asks: Sequence[desk.Ask] = ()
    read: Sequence[readings.Reading] = ()
    live: float = 0
    version: str = ""
    steps: Sequence[tuple[str, bool]] = ()
    pages: Sequence[tuple[str, float]] = ()
    left: Sequence[str] = ()
    hide: Collection[str] = ()
    lead: Said | None = None
    pause: Said | None = None
    unseen: bool = False
    declarations: Sequence[tuple[str, str, float]] = ()
    change: str = ""
    comparison: str = ""


class Point(NamedTuple):
    """One line of the list on the ticket: a step, or something that the reader has found."""

    key: str
    title: str
    done: bool
    note: str = ""


class Want(NamedTuple):
    """What should stand there. `soon` changes with what a person wants to know at once, and `all_` with every word."""

    stage: str
    at: float
    fields: dict[str, str]
    points: list[Point]
    worker: Address | None
    comment: str
    name: str = ""
    pages: Sequence[tuple[str, float]] = ()
    declarations: Sequence[tuple[str, str, float]] = ()

    @property
    def soon(self) -> str:
        blocks: list[object] = [self.fields["blockers"], self.worker, sorted(one.key for one in self.points if one.key[0] == "f")]  # fmt: skip
        if (
            self.stage in (WANTED, MARKED)
            or self.stage == LIVE
            and "/changes-" in self.fields["update"]
        ):
            blocks.append(self.fields["update"])
        if self.declarations:
            blocks.append(self.declarations)
        return neighbours_list.digest([self.stage, *blocks])

    @property
    def all_(self) -> str:
        return neighbours_list.digest([self.stage, self.fields, [[*one] for one in self.points], self.worker, [[*one] for one in self.pages]])  # fmt: skip


def stage(facts: Facts, now: float) -> tuple[str, float]:
    """How far the work is, and since when. A later word or deed counts before an earlier one."""
    handed, reading = facts.handed, _last(facts)
    began = min((one.since for one in facts.who), default=now)
    if facts.live:
        return LIVE, facts.live
    if handed:
        if reading:
            return {readings.GO: GOOD, readings.FIX: BACK}.get(reading.state, READ), reading.when  # fmt: skip
        return WAITS, handed.when
    if last := stands(facts, now):
        return STANDS, last.at
    return WORK, began


def _last(facts: Facts) -> readings.Reading | None:
    """The reading of what was handed in last. One from before says nothing of it."""
    if not facts.handed or not facts.read:
        return None
    last, tip = facts.read[-1], facts.handed.tip
    same = bool(tip) and (last.tip.startswith(tip) or tip.startswith(last.tip))
    return last if same or last.when >= facts.handed.when else None


_STILL: Final = "Stands still since"
"""Only what nobody has stopped and nobody has put off. That is the one that somebody should look at."""


class _Still(NamedTuple):
    """Why nobody works on it, and since when. `since` is the time that the ticket names after the `head`: of a pause it is the same for
    all. `text` stands among what holds it up."""

    at: float
    since: float
    text: str
    head: str = _STILL


def _pause(facts: Facts) -> str:
    """The same words for each ticket of the project."""
    if not facts.pause:
        return ""
    return f"The agents of this project have been paused since {clock(facts.pause.when)}, and this work with them.{_wrote(facts.pause.text)}"  # fmt: skip


def _wrote(text: str) -> str:
    return f" The reason given: “{text.removesuffix('.')}”." if text else ""


def stands(facts: Facts, now: float) -> _Still | None:
    """Why nobody works on it although nobody has said that it is finished, and since when. None as long as somebody does.
    Whoever has stopped it after its own request has the last word. What its lead has said stands below, and says more than how
    the last turn ended."""
    why: list[_Still] = []
    for one in facts.who:
        stop = next((ask for ask in facts.asks if ask.sender == one.address and ask.kind in desk.OUTSIDE), None)  # fmt: skip
        stop = stop if stop and stop.at > one.stopped else None
        last, when, name = one.last, clock(one.last), one.name or "its agent"
        who = one.name or "Its agent"
        if one.state == threads.WAITS:
            why.append(_Still(last, last, f"{who} has a question in its conversation, and waits for the answer."))  # fmt: skip
        elif stop and stop.kind == desk.LIMIT:
            goes = " It goes on by itself as soon as there is room again." if stop.meanwhile == desk.ITSELF else ""  # fmt: skip
            why.append(_Still(stop.at, stop.at, f"The account of {name} has no room left since {clock(stop.at)}.{goes}"))  # fmt: skip
        elif one.state in desk.WORKS or one.state == "queued":
            return None
        elif one.until > now:
            why.append(_Still(last, one.until, f"{who} was put to rest until {clock(one.until)}.", "Rests until"))  # fmt: skip
        elif facts.pause and one.along:
            why.append(_Still(last, facts.pause.when, _pause(facts), "Paused since"))
        elif one.stopped:
            reason = plain(one.why, facts.hide, (facts.key, one.name))
            why.append(_Still(one.stopped, one.stopped, f"{one.by} stopped {name} on {clock(one.stopped)}.{_wrote(reason)}", "Stopped since"))  # fmt: skip
        elif facts.lead:
            why.append(_Still(last, last, "", "Rests since"))
        elif one.state == ELSEWHERE:
            why.append(_Still(last, last, f"{who} went on to other work on {when}, and nobody has said that this is finished."))  # fmt: skip
        elif not one.state:
            why.append(_Still(last, last, f"The conversation of {name} was closed on {when}, and nobody has said that the work is finished."))  # fmt: skip
        elif one.state == "failed" or stop and stop.kind == desk.STOPPED:
            why.append(_Still(last, last, f"{who} stopped with an error on {when}, and has not gone on."))  # fmt: skip
        elif one.state in threads.BY_HAND:
            why.append(_Still(last, last, f"Somebody stopped {name} on {when}.", "Stopped since"))  # fmt: skip
        elif last < one.until:
            why.append(_Still(one.until, one.until, f"{who} rested until {clock(one.until)}, and has not gone on since."))  # fmt: skip
        elif now - last < QUIET_S:
            return None
        else:
            why.append(_Still(last, last, f"{who} ended on {when} without saying whether it is finished."))  # fmt: skip
    return max(why, key=lambda one: one.at, default=None)


_PROVIDERS: Final = (("claude", "Claude"), ("opus", "Claude"), ("gemini", "Gemini"), ("neon", "Gemini"), ("gpt", "Codex"), ("codex", "Codex"), ("astra", "Codex"), ("sol", "Codex"))  # fmt: skip


def provider(model: str) -> str:
    return next((name for word, name in _PROVIDERS if word in model.lower()), "")


def shows(facts: Facts, now: float) -> Want:
    """The words for each field, the list of steps and findings, who works on it, and how far it is."""
    how, at = stage(facts, now)
    still = stands(facts, now)
    of = {facts.key, *(one.name for one in facts.who)}
    said_ = facts.said

    def words_(text: str, most: int = _WORDS) -> str:
        return plain(text, facts.hide, of, most)

    done = sum(ticked for _, ticked in facts.steps)
    many = f" Steps done: {done} of {len(facts.steps)}." if facts.steps else ""
    reading = _last(facts)
    by = f" by {name}" if reading and (name := provider(reading.model)) else ""
    points_ = f"{len(reading.found)} point{'s' * (len(reading.found) != 1)}" if reading else ""  # fmt: skip
    first = {
        WORK: f"In work since {clock(at)}.{many}",
        STANDS: f"{still.head} {clock(still.since)}.{many}" if still else "",
        WAITS: f"Finished since {clock(at)}, and waits to be read by somebody else.",
        READ: f"Finished, and being read{by} since {clock(at)}.",
        BACK: f"Read{by} on {clock(at)}: {points_} to repair before it can go out.",
        GOOD: f"Read{by} on {clock(at)} and found good. It is not live yet.",
        LIVE: f"Live since {clock(at)}{f', as version {facts.version}' * bool(facts.version)}.",
    }[how]  # fmt: skip
    handed = facts.handed
    if handed and (how == LIVE or not said_ or said_.when < handed.when):
        first = f"{first} {words_(handed.text)}".strip()
    elif said_ and (text := words_(said_.text)):
        first += f"\n{_name(facts, said_.sender)} said on {clock(said_.when)}: {text}"
    if how == LIVE and facts.change:
        first += f" {facts.change}"
    came = [
        f"{label}: {text}"
        for label, text in (
            ("How it was tried", words_(handed.seen)),
            ("Different from what was asked", words_(handed.different)),
        )
        if text
    ] if handed else []  # fmt: skip
    if how == LIVE and facts.change and facts.comparison:
        came.append(facts.comparison)
    if handed:
        came += [f"Built by {_called(one)}.{_where(one)}" for one in facts.who]
    open_ = [text for text, ticked in facts.steps if not ticked]
    readable = [text for one in open_ if (text := words_(one, _TITLE))]
    if how == LIVE and readable:
        came.append(f"Never ticked: {' '.join(readable)}")
    goes = how in (WORK, STANDS, BACK)
    in_ = [f"Step in hand: {readable[0]}"] if goes and readable else []
    in_ += [f"{_called(one)} works on it since {clock(one.since)}.{_where(one)}" for one in facts.who] if how == WORK or how == BACK and not still else []  # fmt: skip
    held = holds(facts)
    if how not in (WORK, LIVE) and facts.lead:
        held.insert(0, f"Its lead said on {clock(facts.lead.when)}: {facts.lead.text}")
    if still and how in (STANDS, BACK):
        held[:0] = filter(None, [still.text])
    elif how in (WAITS, READ, GOOD) and (text := _pause(facts)):
        held.insert(0, text)
    next_ = {
        WORK: f"After that: {readable[1]}" if len(readable) > 1 else "",
        STANDS: "",
        WAITS: "",
        READ: "",
        BACK: "Its agent repairs the points in the list, and the same reader looks at them again.",
        GOOD: "It goes out with the next version.",
        LIVE: "",
    }[how]  # fmt: skip
    if handed and (text := words_(handed.unchecked)) and text.lower() not in ("nothing.", "none.", "no."):  # fmt: skip
        next_ = f"{next_}\nNot done: {text}".strip()
    if how == LIVE and facts.left:
        next_ = f"{next_}\nIt can be closed once this is shown: {'; '.join(facts.left)}.".strip()  # fmt: skip
    fields = {
        "update": first,
        "completed": "\n".join(came),
        "in_progress": "\n".join(in_),
        "blockers": "\n".join(held),
        "next_action": next_,
    }
    worker = facts.who[-1].address if facts.who else None
    return Want(
        how,
        at,
        fields,
        _points(facts),
        worker,
        first,
        facts.who[-1].name if facts.who else "",
        facts.pages,
        facts.declarations,
    )


def _name(facts: Facts, sender: Address) -> str:
    return next((one.name for one in facts.who if one.address == sender and one.name), "Its agent")  # fmt: skip


def _called(one: Who) -> str:
    return one.name or "An agent"


def _where(one: Who) -> str:
    """Colophon shows the conversation itself with a link, but it takes no child of another one, so of that the link stands here."""
    if colophon_tickets.takes_conversation(talk(one.address)):
        return ""
    return f" Its conversation: {move_t3.link(*one.address)}"


def talk(who: Address) -> dict[str, str]:
    return {"kind": "t3", "environment_id": who[0], "thread_id": who[1]}


def holds(facts: Facts) -> list[str]:
    found: list[str] = []
    for ask in facts.asks:
        if ask.kind not in desk.KINDS:
            continue
        text = plain(ask.text, facts.hide, {facts.key, ask.unit, *(one.name for one in facts.who)})  # fmt: skip
        head = {desk.WORD: "It needs a decision", desk.STUCK: "It is stuck", desk.DONT: "Its agent advises against going on"}[ask.kind]  # fmt: skip
        more = plain(ask.meanwhile, facts.hide)
        found.append(f"{head} since {clock(ask.when)}{f': {text}' if text else '. The reason is in its conversation.'}{f' Meanwhile: {more}' * bool(more)}")  # fmt: skip
    return found


_FOUND: Final = re.compile(r"^(?P<weight>[A-Z]+)\s+(?P<where>\S+)\s*(?:·\s*)?(?P<what>.*)$")  # fmt: skip


def _points(facts: Facts) -> list[Point]:
    """A step that only its agent understands is counted all the same, and stands in no list for a person. What the next verdict
    doesn't name again is repaired."""
    found: list[Point] = []
    of = {facts.key, *(one.name for one in facts.who)}
    for text, done in facts.steps:
        if title := plain(text, facts.hide, of, _TITLE):
            found.append(Point(f"step:{text}", title.removesuffix("."), done))
    read = [one for one in facts.read if one.state in (readings.FIX, readings.GO)]
    for number, one in enumerate(read):
        found += [_found(one, text, number < len(read) - 1) for text in one.found if one.state == readings.FIX]  # fmt: skip
    return found


def _found(of: readings.Reading, text: str, done: bool) -> Point:
    by = provider(of.model)
    note = f"Found by the reader{f' ({by})' * bool(by)} on {clock(of.when)}."
    what = text
    if parts := _FOUND.match(text):
        what, _, when = parts["what"].partition(" · ")
        note += f" Where: {parts['where']}{f'. When: {when}' * bool(when)}"
    title = f"To repair: {what}"
    if len(title) > _TITLE:
        note = f"{what}\n{note}"
        title = title[: _TITLE - 1].rsplit(" ", 1)[0] + "…"
    return Point(f"found:{of.id}:{text}", title, done, note)


def wanted(at: float, answer: str, known: bool) -> Want:
    """A person has set the ticket to start, and nobody works on it yet."""
    first = f"Wanted now since {clock(at)}." + (" Whoever leads the project has it on their desk." if known else "")  # fmt: skip
    if answer:
        first += (
            f"\nThe lead said: {plain(answer) or 'the answer stands on their desk.'}"
        )
    fields = {**dict.fromkeys(FIELDS, ""), "update": first}
    return Want(WANTED, at, fields, [], None, "")


def signed(text: str, at: float) -> str:
    """One text of the program, with the line that says so. Whatever stands below that line is somebody else's."""
    return f"{text}\n{SIGN}{clock(at)}" if text else ""


SIGN: Final = "— written by itself, "


def apart(field: str, ours: Collection[str]) -> tuple[str, str]:
    """What the program has written in a field, and what others have. Only what stands there word for word as it was written counts as
    the program's, also if somebody has written something above it."""
    for one in sorted(filter(None, ours), key=len, reverse=True):
        before, found, after = f"\n{field}\n".partition(f"\n{one}\n")
        if found:
            return one, together(before.strip("\n"), after.strip("\n"))
    return "", field


def signed_part(field: str) -> str:
    """What looks like a text of the program: all until the end of the first line with its sign. Empty if there is none."""
    if (at := field.find(SIGN)) < 0:
        return ""
    end = field.find("\n", at)
    return field if end < 0 else field[:end]


def together(ours: str, theirs: str) -> str:
    return "\n\n".join(filter(None, (ours, theirs)))


def row(one: Point) -> Row:
    return {"title": one.title, "state": "done" if one.done else "open", "note": one.note or None}  # fmt: skip
