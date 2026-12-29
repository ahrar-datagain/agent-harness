import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

type Who = tuple[str, str]
type Text = tuple[str, str]

STATES: Final = frozenset("begins commands compact faults leads lessons migrations others rules sent scale".split()) | {"same file"}
HELPS: Final = frozenset({"picture", "where"})
WHOLE: Final = frozenset({"picture"})
CLOCK: Final = "clock"
SKILL: Final = "skill/"
CLOCK_S: Final = 300
ONCE: Final = "\x02"
EVERY: Final = "\x01"
ABOUT: Final = "\x03"
_OUT: Final = "-"
KEPT_S: Final = 2 * 86_400
SILENT: Final = "antigravity:"
SILENT_S: Final = 3 * 3600
MOST: Final = 1_000

_TIMES: Final = re.compile(
    r"(?<!since )\b\d{1,2}:\d{2}(?::\d{2})?\b|\b\d{4}-\d{2}-\d{2}\b"
    r"|\b\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b"
    r"|(?<![\w.:/#-])\d[\d.,]* ?(?:ms|s|sec|seconds?|m|min|minutes?|h|hours?|d|days?)\b"
)
_COUNTS: Final = re.compile(
    r"(?<![\w.:/#-])\d[\d.,]*(?= ?(?:%|(?:MB|GB|CPU|more|others?|older|open|unread|dated|notes?|messages?|threads?|agents?|files?|"
    r"dirty|unclaimed|active|stale|repeated|consecutive|fails|pending|without|of (?:them|\d+)|red)\b))|(?<==)\d+\b|(?<=\bby )\d+\b"
)


_MANY: Final = re.compile(r"([#0] (?:\w+ )?(?:other|note|message|thread|agent|file))s\b")


def _some(found: re.Match[str]) -> str:
    none = not found[0].strip("0.,") and not found.string.startswith(" dirty", found.end())
    return "0" if none else "#"


def core(line: str) -> str:
    return _plain(_COUNTS.sub(_some, _TIMES.sub("#", line)))


def _plain(line: str) -> str:
    return _MANY.sub(r"\1", " ".join(line.split()))


def _mark(line: str) -> str:
    return hashlib.blake2s(core(line).encode(), digest_size=8).hexdigest()


def _about(line: str) -> str:
    said = _plain(_COUNTS.sub("#", _TIMES.sub("#", line)))
    return hashlib.blake2s(said.encode(), digest_size=8).hexdigest()


@dataclass
class _Heard:
    began: float
    last: float
    clock: float = 0.0
    lines: dict[str, str] = field(default_factory=dict[str, str])
    skills: set[str] = field(default_factory=set[str])

    def new(self, line: str) -> bool:
        topic, _, said = line.rpartition(ABOUT)
        mark = _mark(said)
        key = _mark(topic) if topic else _about(said)
        known = self.lines.pop(key, None)
        left_out = known == _OUT + mark
        self.lines[key] = known if known and left_out else mark
        return known != mark and not left_out


class Told:
    def __init__(self, file: Path) -> None:
        self.file = file
        self.of: dict[Who, _Heard] = {}
        self.changed = False

    def begins(self, who: Who) -> None:
        self.changed |= self.of.pop(who, None) is not None

    def learned(self, who: Who) -> set[str]:
        heard = self.of.get(who)
        return heard.skills.copy() if heard else set()

    def read(self, who: Who, skill: str, now: float) -> None:
        heard = self._heard(who, now)
        heard.skills.add(skill)
        heard.last, self.changed = now, True

    def says(
        self,
        who: Who,
        texts: Iterable[Text],
        now: float,
        turn: bool,
        room: float = float("inf"),
        size: Callable[[Text], int] = lambda one: len(one[1]),
    ) -> tuple[list[Text], list[Text]]:
        heard = self._heard(who, now)
        out: list[Text] = []
        goes = False
        rest = [one for text in sorted(texts, key=_waits) for one in _pieces(*text, room)]
        while rest:
            part, text = rest[0]
            before = heard.lines.copy()
            skill = part.startswith(SKILL)
            if skill:
                said = "" if part.partition(".")[0] in heard.skills or part in heard.skills else text
            elif part == CLOCK:
                said = text if turn or not 0 <= now - heard.clock < CLOCK_S else ""
                heard.clock = now if said else heard.clock
            else:
                said = _left(heard, part, text)
            needs = size((part, said)) if said else 0
            if part != CLOCK and goes and needs > room:
                heard.lines = before
                break
            if said:
                if skill:
                    heard.skills.add(part.removesuffix(".end"))
                    part = "skills"
                out.append((part, said))
            if needs:
                goes = True
                room -= needs + 2
            del rest[0]
        if out:
            heard.last, self.changed = now, True
        return out, [one for one in rest if one[0] != CLOCK]

    def left_out(self, who: Who, told: Iterable[Text], went: Iterable[Text]) -> None:
        all_, out = (Counter(line for _, text in texts for line in text.split("\n")) for texts in (told, went))
        gone = {_mark(line) for line in all_ - out if line.strip()}
        if gone and (heard := self.of.get(who)):
            heard.lines |= {key: _OUT + mark for key, mark in heard.lines.items() if mark in gone}

    def again(self) -> None:
        for heard in self.of.values():
            if gone := [key for key, mark in heard.lines.items() if mark.startswith(_OUT)]:
                self.changed = True
                for key in gone:
                    del heard.lines[key]

    def _heard(self, who: Who, now: float) -> _Heard:
        known = self.of.get(who)
        lasts = SILENT_S if who[0].startswith(SILENT) else float("inf")
        if known is None or not who[0] or not 0 <= now - known.began < lasts:
            known = _Heard(now, now, skills=known.skills if known else set())
            if who[0]:
                self.of[who] = known
        return known

    def tidy(self, now: float) -> None:
        for who in [who for who, one in self.of.items() if not -60 < now - one.last < KEPT_S]:
            del self.of[who]
            self.changed = True
        for one in self.of.values():
            for mark in [*one.lines][:-MOST]:
                del one.lines[mark]

    def save(self) -> None:
        from harness_core import files

        if self.changed:
            rows = [[*who, one.began, one.last, one.clock, one.lines | dict.fromkeys(one.skills, "")] for who, one in self.of.items()]
            files.atomic_write(self.file, json.dumps(rows).encode(), durable=False)
            self.changed = False

    def load(self) -> None:
        try:
            rows: list[Any] = json.loads(self.file.read_bytes())
            self.of = {
                (str(session), str(agent)): _Heard(
                    float(began),
                    float(last),
                    float(clock),
                    {k: v for k, v in lines.items() if not k.startswith(SKILL)},
                    {k for k in lines if k.startswith(SKILL)},
                )
                for session, agent, began, last, clock, lines in rows
            }
        except OSError, ValueError, TypeError, AttributeError:
            self.of = {}


def _waits(text: Text) -> int:
    if text[0] == "captains":
        return -1
    if text[0].startswith(SKILL):
        return 2 if "." in text[0] and not text[0].endswith(".0") else 0
    return (text[0] in STATES) + 2 * (text[0] in HELPS)


def _pieces(part: str, text: str, room: float) -> Iterable[Text]:
    while (part in STATES or part == "captains") and len(text) > room and (cut := text.rfind("\n", 1, int(room))) > 0:
        yield part, text[:cut]
        text = text[cut + 1 :]
    yield part, text


def _left(heard: _Heard, part: str, text: str) -> str:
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
    return "\n".join(ONCE + line for line in text.split("\n") if line)


def about(topic: str, line: str) -> str:
    return f"{topic}{ABOUT}{line}"


def in_event(text: str) -> str:
    return "\n".join(line[1:] if line[:1] == EVERY else once(line) for line in text.split("\n"))


def foreign(text: str) -> str:
    return text.translate(dict.fromkeys(map(ord, (ONCE, EVERY, ABOUT))))


def plain(text: str) -> str:
    return "\n".join(foreign(line.rpartition(ABOUT)[2]) for line in text.split("\n"))
