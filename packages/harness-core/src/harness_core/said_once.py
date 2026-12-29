"""What an agent has been told in its present conversation, so that nothing is said to it twice.

Every text of a hook goes through `Told.says` right before it leaves, whichever part it is of and for whichever provider. There
are two kinds. A **state** is how something stands: who else works there, which migrations there are, how the project is. Each line
of it is said once, and again when it says something else. Times, ages and counts alone are nothing else. An **event** is something
that has just happened, such as somebody's message, a result or a verdict. It is said as it is, always: two of them can read the
same, and whoever it comes from has already noted that it was handed over.

What has happened goes before how something stands, and what is only a help goes last: if not all fits into one answer, a message or a
red check is never what waits.

It begins anew where the agent knows nothing of it any more: in a new conversation and after a summary. If what is kept can't be
read, everything is said."""

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

type Who = tuple[str, str]
"""The conversation, and the helper in it if it is one. A helper has read nothing of what the others were told."""
type Text = tuple[str, str]
"""Which part says it, and what."""

STATES: Final = frozenset(
    "begins commands compact faults leads lessons migrations others rules sent scale".split()
) | {"same file"}
"""The parts of the listener that say how something stands. Whatever isn't named here counts as an event, because to repeat
something costs a few words, and to swallow a message costs the message."""
HELPS: Final = frozenset({"picture", "where"})
"""Long, and nobody misses it for a step."""
WHOLE: Final = frozenset({"picture"})
"""Said once in a conversation, as one piece, whatever it says by then."""
CLOCK: Final = "clock"
CLOCK_S: Final = 300
"""So long an agent knows how late it is."""
ONCE: Final = "\x02"
"""Before a line of an event that only explains how to deal with it, as in every one of its kind."""
EVERY: Final = "\x01"
"""Before a line of a state that is to be said each time all the same."""
ABOUT: Final = "\x03"
"""Behind what a line is about. Such a line is compared with the last one about the same, and not with all that were said: what
clashed, then didn't, and clashes again is said three times."""
_OUT: Final = "-"
"""Before what is kept of a line that a trial has left out (`improve`). It counts as not said as soon as the trial is over."""
KEPT_S: Final = 2 * 86_400
"""After so long without a word a conversation has everything told anew."""
SILENT: Final = "antigravity:"
"""How the conversations of a provider begin that never says when it has summed up."""
SILENT_S: Final = 3 * 3600
"""So for them everything counts as new after this time."""
MOST: Final = 1_000
"""So many lines are kept for one conversation, the latest. That is some days of work."""

_TIMES: Final = re.compile(
    r"(?<!since )\b\d{1,2}:\d{2}(?::\d{2})?\b|\b\d{4}-\d{2}-\d{2}\b"
    r"|\b\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b"
    r"|(?<![\w.:/#-])\d[\d.,]* ?(?:ms|s|sec|seconds?|m|min|minutes?|h|hours?|d|days?)\b"
)
"""Times and ages. Since when something is so doesn't move as long as it is so. Any other time may."""
_COUNTS: Final = re.compile(
    r"(?<![\w.:/#-])\d[\d.,]*(?= ?(?:%|(?:MB|GB|CPU|more|others?|older|open|unread|dated|notes?|messages?|threads?|agents?|files?|"
    r"dirty|unclaimed|active|stale|repeated|consecutive|fails|pending|without|of (?:them|\d+)|red)\b))|(?<==)\d+\b|(?<=\bby )\d+\b"
)
"""A number counts something if one of these stands behind it, or it stands behind `=` or "by". Any other is a name: a migration, a
ticket, a line."""


_MANY: Final = re.compile(
    r"([#0] (?:\w+ )?(?:other|note|message|thread|agent|file))s\b"
)


def _some(found: re.Match[str]) -> str:
    """None and some are not the same: "0 red" and "1 red" say something else. Of files not yet committed whoever has them knows."""
    none = not found[0].strip("0.,") and not found.string.startswith(
        " dirty", found.end()
    )
    return "0" if none else "#"


def core(line: str) -> str:
    """A line without what changes by itself."""
    return _plain(_COUNTS.sub(_some, _TIMES.sub("#", line)))


def _plain(line: str) -> str:
    """One file and two files are the same words."""
    return _MANY.sub(r"\1", " ".join(line.split()))


def _mark(line: str) -> str:
    return hashlib.blake2s(core(line).encode(), digest_size=8).hexdigest()


def _about(line: str) -> str:
    """What a line is about that doesn't say so itself: the same words with any number. So what gets worse, better and worse again is
    said each time."""
    said = _plain(_COUNTS.sub("#", _TIMES.sub("#", line)))
    return hashlib.blake2s(said.encode(), digest_size=8).hexdigest()


@dataclass
class _Heard:
    """What one conversation has been told. `clock` is when it saw the time last, and `began` when it knew nothing."""

    began: float
    last: float
    clock: float = 0.0
    lines: dict[str, str] = field(default_factory=dict[str, str])

    def new(self, line: str) -> bool:
        """Whether it hasn't been told this line. From now on it has. One that is still so stays among the latest."""
        topic, _, said = line.rpartition(ABOUT)
        mark = _mark(said)
        key = _mark(topic) if topic else _about(said)
        known = self.lines.pop(key, None)
        left_out = known == _OUT + mark
        self.lines[key] = known if known and left_out else mark
        return known != mark and not left_out


class Told:
    """All conversations of this machine. Only the front of the listener has one, and everything it says goes through it."""

    def __init__(self, file: Path) -> None:
        self.file = file
        self.of: dict[Who, _Heard] = {}
        self.changed = False

    def begins(self, who: Who) -> None:
        """This conversation is new, or was just summed up."""
        self.changed |= self.of.pop(who, None) is not None

    def says(
        self,
        who: Who,
        texts: Iterable[Text],
        now: float,
        turn: bool,
        room: float = float("inf"),
        size: Callable[[Text], int] = lambda one: len(one[1]),
    ) -> tuple[list[Text], list[Text]]:
        """What of these is to be said now, and what no longer fits into so many letters. That doesn't count as told. At the
        beginning of a turn the time always is said. `size` is how much of a text really goes out."""
        heard = self._heard(who, now)
        out: list[Text] = []
        goes = False
        rest = [
            one for text in sorted(texts, key=_waits) for one in _pieces(*text, room)
        ]
        while rest:
            part, text = rest[0]
            before = heard.lines.copy()
            if part == CLOCK:
                said = text if turn or not 0 <= now - heard.clock < CLOCK_S else ""
                heard.clock = now if said else heard.clock
            else:
                said = _left(heard, part, text)
            needs = size((part, said)) if said else 0
            if part != CLOCK and goes and needs > room:
                heard.lines = before
                break
            if said:
                out.append((part, said))
            if needs:
                goes = True
                room -= needs + 2
            del rest[0]
        if out:
            heard.last, self.changed = now, True
        return out, [one for one in rest if one[0] != CLOCK]

    def left_out(self, who: Who, told: Iterable[Text], went: Iterable[Text]) -> None:
        """Of what was to be said only this went out. The rest is kept as not said, so that it isn't asked for at each step."""
        all_, out = (Counter(line for _, text in texts for line in text.split("\n")) for texts in (told, went))  # fmt: skip
        gone = {_mark(line) for line in all_ - out if line.strip()}
        if gone and (heard := self.of.get(who)):
            heard.lines |= {
                key: _OUT + mark for key, mark in heard.lines.items() if mark in gone
            }

    def again(self) -> None:
        """A trial is over. What it has left out was never said."""
        for heard in self.of.values():
            if gone := [
                key for key, mark in heard.lines.items() if mark.startswith(_OUT)
            ]:
                self.changed = True
                for key in gone:
                    del heard.lines[key]

    def _heard(self, who: Who, now: float) -> _Heard:
        """Whoever asks without a name is nobody in particular, and nothing is kept for them."""
        known = self.of.get(who)
        lasts = SILENT_S if who[0].startswith(SILENT) else float("inf")
        if known is None or not who[0] or not 0 <= now - known.began < lasts:
            known = _Heard(now, now)
            if who[0]:
                self.of[who] = known
        return known

    def tidy(self, now: float) -> None:
        for who in [who for who, one in self.of.items() if not -60 < now - one.last < KEPT_S]:  # fmt: skip
            del self.of[who]
            self.changed = True
        for one in self.of.values():
            for mark in [*one.lines][:-MOST]:
                del one.lines[mark]

    def save(self) -> None:
        """For whoever goes on after this one. If it ends without that, its last minute is said once more."""
        from harness_core import files

        if self.changed:
            rows = [[*who, one.began, one.last, one.clock, one.lines] for who, one in self.of.items()]  # fmt: skip
            files.atomic_write(self.file, json.dumps(rows).encode(), durable=False)
            self.changed = False

    def load(self) -> None:
        """Whatever is wrong with the file: then nobody has been told anything."""
        try:
            rows: list[Any] = json.loads(self.file.read_bytes())
            self.of = {
                (str(session), str(agent)): _Heard(
                    float(began), float(last), float(clock), dict(lines)
                )  # fmt: skip
                for session, agent, began, last, clock, lines in rows
            }
        except OSError, ValueError, TypeError, AttributeError:
            self.of = {}


def _waits(text: Text) -> int:
    """How long something can wait: what has happened not at all, how something stands for a step, and a mere help for as long as it
    takes. A part that nobody has thought of here has something urgent to say."""
    if text[0] == "captains":
        return -1
    return (text[0] in STATES) + 2 * (text[0] in HELPS)


def _pieces(part: str, text: str, room: float) -> Iterable[Text]:
    """A state that is too long for one answer goes out in several. An event is somebody's words, and stays whole."""
    while (part in STATES or part == "captains") and len(text) > room and (cut := text.rfind("\n", 1, int(room))) > 0:  # fmt: skip
        yield part, text[:cut]
        text = text[cut + 1 :]
    yield part, text


def _left(heard: _Heard, part: str, text: str) -> str:
    """What of a text is to be said. Of an event only its own explanations can go, and nothing that somebody has written. A gap
    stays only between two lines that are said."""
    out: list[str] = []
    if part in WHOLE:
        return text if heard.new(f"{part}{ABOUT}{part}") else ""
    if part not in STATES:
        if ONCE not in text:
            return text
        for line in text.split("\n"):
            if line[:1] != ONCE:
                out.append(line)
            elif heard.new(line[1:]):
                out.append(line[1:])
        return "\n".join(out).strip("\n")
    gap = False
    for line in text.split("\n"):
        if not line.strip():
            gap = bool(out)
        elif line[:1] == EVERY or heard.new(line):
            out += [""] * gap + [line.removeprefix(EVERY).rpartition(ABOUT)[2]]
            gap = False
    return "\n".join(out)


def once(text: str) -> str:
    """An explanation inside an event. Each of its lines is said once in a conversation."""
    return "\n".join(ONCE + line for line in text.split("\n") if line)


def about(topic: str, line: str) -> str:
    """A line of a state that can go back to how it was, with what it is about."""
    return f"{topic}{ABOUT}{line}"


def in_event(text: str) -> str:
    """The lines of a state for a part that says events: each once, and what is said each time as it is."""
    return "\n".join(
        line[1:] if line[:1] == EVERY else once(line) for line in text.split("\n")
    )


def foreign(text: str) -> str:
    """What somebody else has written. Nothing in it may be taken for one of our marks."""
    return text.translate(dict.fromkeys(map(ord, (ONCE, EVERY, ABOUT))))


def plain(text: str) -> str:
    """The same text for whoever doesn't come through here, such as a person at a terminal or a message."""
    return "\n".join(foreign(line.rpartition(ABOUT)[2]) for line in text.split("\n"))
