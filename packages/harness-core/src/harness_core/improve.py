import hashlib
import json
import math
import re
import time
from collections.abc import Container, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from harness_core import files, halves, starts, texts

if TYPE_CHECKING:
    from harness_core import paths, said_once
    from harness_core.bench import sure

type Row = dict[str, Any]
type Who = tuple[str, str]

STEPS: Final = 10
DAY_S: Final = 86_400
LEAST: Final = 20
SEEN: Final = 30
SOONEST_S: Final = 2 * DAY_S
LONGEST_S: Final = 14 * DAY_S
AGAIN_S: Final = 60 * DAY_S
OFTEN: Final = 50
KEPT_DAYS: Final = 14
SAID_DAYS: Final = 4
SAYS_S: Final = 600
PART: Final = "improve"

GONE: Final = "gone"
STAYS: Final = "stays"

WORKS: Final = "it does what it is for"
FAILS: Final = "without it more steps fail"
READS: Final = "without it they read more"
SAME: Final = "no difference that matters"
OPEN: Final = "no answer in two weeks"
MEASURES: Final = (WORKS, FAILS, READS)


class Found(NamedTuple):
    says: str
    why: str
    at: float
    with_: tuple[int, int] = (0, 0)
    without: tuple[int, int] = (0, 0)
    words: int = 0


_BY_HAND: Final = 1_798_329_600.0
KNOWN: Final[dict[str, Found]] = {
    "clock": Found(STAYS, WORKS, _BY_HAND, (62, 64), (62, 103)),
    "same place": Found(STAYS, WORKS, _BY_HAND, (246, 200), (246, 30)),
    "start: ask first": Found(STAYS, WORKS, _BY_HAND, (454, 55), (357, 10)),
}


def folder(state: Path) -> Path:
    return state / "listener"


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


@dataclass(slots=True)
class Window:
    key: str
    left: int = STEPS
    did: int = 0
    failed: int = 0
    letters: int = 0


@dataclass
class Said:
    file: Path
    days: dict[str, dict[str, list[int]]] = field(default_factory=dict[str, dict[str, list[int]]])  # fmt: skip
    trial: str = ""
    since: float = 0.0
    gone: frozenset[str] = frozenset()
    cases: dict[str, list[int]] = field(default_factory=dict[str, list[int]])
    open: dict[Who, Window] = field(default_factory=dict[Who, Window])
    changed: bool = False

    def _goes(self, name: str, who: Who, thread: str, now: float) -> bool:
        return name not in self.gone and (
            name != self.trial or self._gets(who, thread, now)
        )

    def size(self, who: Who, thread: str, said: said_once.Text, now: float) -> int:
        if not self.trial and not self.gone:
            return len(said[1])
        goes = [
            piece
            for name, piece in texts.named(*said)
            if self._goes(name, who, thread, now)
        ]
        return len("\n".join(goes))

    def lets(self, who: Who, thread: str, said: Iterable[said_once.Text], now: float) -> list[said_once.Text]:  # fmt: skip
        out: list[said_once.Text] = []
        today = self.days.setdefault(_day(now), {})
        for part, text in said:
            kept: list[str] = []
            for name, piece in texts.named(part, text):
                if name == self.trial:
                    self._opens(who, thread, now)
                if not self._goes(name, who, thread, now):
                    continue
                kept.append(piece)
                row = today.setdefault(name, [0, 0])
                row[0] += 1
                row[1] += len(piece.split())
            if left := "\n".join(kept).strip("\n"):
                out.append((part, left))
        self.changed = True
        return out

    def _over(self, now: float) -> bool:
        return now - self.since > LONGEST_S + DAY_S

    def _counts(self, who: Who, now: float) -> bool:
        return not self._over(now) and bool(who[0]) and not who[0].startswith("antigravity:")  # fmt: skip

    def _gets(self, who: Who, thread: str, now: float) -> bool:
        return not self._counts(who, now) or halves.with_it(self.trial, thread)

    def _opens(self, who: Who, thread: str, now: float) -> None:
        if self._counts(who, now) and who not in self.open:
            side = "+" if halves.with_it(self.trial, thread) else "-"
            key = hashlib.blake2s(f"{thread}\n{who[1]}".encode(), digest_size=8)
            self.open[who] = Window(side + key.hexdigest())

    def step(self, one: Window, did: bool, failed: bool, letters: int) -> None:
        if not one.left:
            return
        one.left -= 1
        one.did |= did
        one.failed += failed
        one.letters += letters
        if one.left:
            return
        for who in [who for who, its in self.open.items() if its is one]:
            del self.open[who]
            row = self.cases.setdefault(one.key, [0, 0, 0, 0])
            row[0] += 1
            row[1] += one.did
            row[2] += one.failed
            row[3] += round(8 * math.log2(1 + one.letters))
            self.changed = True

    def follow(self, state: Path) -> bool:
        decided, before = decisions(state), (self.gone, self.trial, self.since)
        self.gone = frozenset(name for name, one in found(decided).items() if one.says == GONE and texts.can_be_tried(name))  # fmt: skip
        trial = _trial(decided)
        now = (trial["name"], trial["since"]) if texts.can_be_tried(trial["name"]) else ("", 0.0)  # fmt: skip
        if now != (self.trial, self.since):
            (self.trial, self.since), self.cases, self.open, self.changed = now, {}, {}, True  # fmt: skip
        return before != (self.gone, self.trial, self.since) or bool(self.trial) and self._over(time.time())  # fmt: skip

    def tidy(self, there: Container[Who]) -> None:
        self.open = {who: one for who, one in self.open.items() if who in there}

    def load(self) -> None:
        with suppress(OSError, ValueError, TypeError, AttributeError):
            said: Row = json.loads(self.file.read_bytes())
            self.days, self.cases = dict(said["days"]), dict(said["cases"])
            self.trial, self.since = str(said["trial"]), float(said["since"])
            self.open = {(a, b): Window(*row) for a, b, *row in said["open"]}

    def save(self) -> None:
        if not self.changed:
            return
        self.days = dict(sorted(self.days.items())[-KEPT_DAYS:])
        open_ = [[*who, one.key, one.left, one.did, one.failed, one.letters] for who, one in self.open.items()]  # fmt: skip
        row = {"days": self.days, "trial": self.trial, "since": self.since, "cases": self.cases, "open": open_}  # fmt: skip
        files.atomic_write(self.file, json.dumps(row).encode(), durable=False)
        self.changed = False


_FAILED: Final = re.compile(r"\W*(?:exit code [1-9]|error|<tool_use_error>)", re.I)


def seen(name: str, calls: Iterable[Row]) -> tuple[bool, bool]:
    from harness_core.radar import tool_failed

    shows, did, failed = re.compile(texts.TEXTS[name].shows, re.M), False, False
    for call in calls:
        did = did or bool(shows.search(f"{call.get('tool_name')} {json.dumps(call.get('tool_input'))}"))  # fmt: skip
        answer = call.get("tool_response")
        head = cast(Row, answer).get("stdout", "") if isinstance(answer, dict) else answer  # fmt: skip
        failed = failed or tool_failed(call) or bool(_FAILED.match(str(head)[:60]))
    return did, failed


def decisions(state: Path) -> Row:
    said = files.read_state(folder(state) / "improve.json", default={})
    return cast(Row, said) if isinstance(said, dict) else {}


def _trial(decided: Row) -> Row:
    return cast(Row, decided.get("trial") or {"name": "", "since": 0.0})


def _decide(state: Path, said: Row) -> None:
    files.atomic_write(folder(state) / "improve.json", json.dumps(said).encode())


def found(decided: Row) -> dict[str, Found]:
    out = dict(KNOWN)
    for name, row in cast(dict[str, list[Any]], decided.get("found") or {}).items():
        says, why, at, with_, without, words = row
        if name in texts.TEXTS:
            out[name] = Found(says, why, at, tuple(with_), tuple(without), words)
    return out


def own(state: Path) -> Row:
    said = Said(folder(state) / "texts.json")
    said.load()
    sums = [[[*one] for one in _sums([row for key, row in said.cases.items() if key[0] == side])] for side in "+-"]  # fmt: skip
    trial = {"name": said.trial, "since": said.since} if said.trial else {}
    days = dict(sorted(said.days.items())[-SAID_DAYS:])
    return {"days": days, "trial": trial, "sums": sums, "starts": starts.own(state, time.time())}  # fmt: skip


def _sums(rows: Sequence[list[int]]) -> list[sure.Sums]:
    from harness_core.bench import sure

    return [sure.Sums.of((row[0], row[n]) for row in rows) for n in range(1, len(MEASURES) + 1)]  # fmt: skip


def exchange(state: Path, last: Row, others: Iterable[Row], now: float) -> Row | None:
    decided = before = decisions(state)
    for one in others:
        if (theirs := cast(Row, one.get("decided") or {})) and theirs["at"] > decided.get("at", 0):  # fmt: skip
            decided = theirs
    if decided != before:
        _decide(state, decided)
    if last.get("decided", {}).get("at") == decided.get("at") and now - last.get("counted", 0) < SAYS_S:  # fmt: skip
        return None
    return {**own(state), "counted": now, "decided": decided}


def judge(name: str, with_: list[sure.Sums], without: list[sure.Sums], tried_s: float) -> tuple[str, str] | None:  # fmt: skip
    from harness_core.bench import sure

    if min(with_[0].cases, without[0].cases) >= LEAST:
        same = tried_s >= SOONEST_S and with_[0].got >= SEEN
        matters = with_[0].rate / 3, max(with_[1].rate, 0.1) / 4, 8 * 0.6
        for why, one, other, much in zip(MEASURES, with_, without, matters, strict=True):  # fmt: skip
            low, high = sure.always(one, other, much)
            if why == WORKS and not texts.TEXTS[name].less:
                low, high = -high, -low
            if low > 0:
                return STAYS, why
            same = same and (why != WORKS or high < much)
        if same:
            return GONE, SAME
    return (STAYS, OPEN) if tried_s >= LONGEST_S else None


def each_day(said: Iterable[Row], now: float) -> dict[str, tuple[int, int]]:
    days: dict[str, dict[str, list[int]]] = {}
    for one in said:
        for day, names in cast(dict[str, dict[str, list[int]]], one.get("days") or {}).items():  # fmt: skip
            if _day(now - SAID_DAYS * DAY_S) < day < _day(now):
                for name, (times, words) in names.items():
                    row = days.setdefault(day, {}).setdefault(name, [0, 0])
                    row[0] += times
                    row[1] += words
    names = {name for one in days.values() for name in one}
    rows = {name: [one.get(name, [0, 0]) for one in days.values()] for name in names}
    return {name: (sum(a for a, _ in row) // len(row), sum(b for _, b in row) // len(row)) for name, row in rows.items()}  # fmt: skip


def next_(known: dict[str, Found], daily: dict[str, tuple[int, int]], now: float) -> str:  # fmt: skip
    free = [
        (words, name)
        for name, (times, words) in daily.items()
        if texts.can_be_tried(name) and times >= OFTEN
        if (one := known.get(name)) is None
        or (one.says == STAYS and now - one.at > AGAIN_S)  # fmt: skip
    ]
    return max(free, default=(0, ""))[1]


def after(decided: Row, said: list[Row], now: float) -> Row:
    from harness_core.bench import sure

    trial, daily, known = _trial(decided), each_day(said, now), found(decided)
    if name := trial["name"]:
        one = other = [sure.Sums()] * len(MEASURES)
        for its in said:
            if its.get("trial") == trial:
                one, other = ([a.plus(sure.Sums(*b)) for a, b in zip(side, more, strict=True)] for side, more in zip((one, other), its["sums"], strict=True))  # fmt: skip
        what = judge(name, one, other, now - trial["since"])
        if not what:
            return decided
        with_, without = ((side[0].cases, round(1000 * side[0].rate)) for side in (one, other))  # fmt: skip
        known[name] = Found(*what, now, with_, without, daily.get(name, (0, 0))[1])
    new = next_(known, daily, now)
    if not name and not new:
        return decided
    rows = {name: [*one] for name, one in known.items() if one != KNOWN.get(name)}
    return {"at": now, "trial": {"name": new, "since": now} if new else {}, "found": rows}  # fmt: skip


def everywhere(config: paths.HarnessPaths) -> list[Row]:
    from harness_core import neighbours, neighbours_list, threads

    here, said = threads.machine(), [own(config.state)]
    with neighbours.opened(config.state) as db:
        if db:
            rows = neighbours_list.parts(db, neighbours_list.TEXTS)
            said += [one.said for one in rows if one.machine != here]
    return said


def look(config: paths.HarnessPaths, now: float) -> None:
    from harness_core import shared, who_hears

    if (place := shared.place(config)) and not place.here:
        return
    before, said = decisions(config.state), everywhere(config)
    if (decided := after(before, said, now)) != before:
        _decide(config.state, decided)
    who_hears.matter(config.state, PART, "THE HARNESS", week(found(decided), now))
    grown = starts.tell(config.state, [one["starts"] for one in said if one.get("starts")], now)  # fmt: skip
    who_hears.matter(config.state, starts.PART, "THE HARNESS", grown)


def week(known: dict[str, Found], now: float) -> str:
    begins = (now // DAY_S - 4) // 7 * 7 * DAY_S + 4 * DAY_S
    new = {name: one for name, one in known.items() if begins - 7 * DAY_S <= one.at < begins}  # fmt: skip
    gone = [f'"{name}" ({one.words:,} words a day; {rates(one)})' for name, one in new.items() if one.says == GONE]  # fmt: skip
    stays = [f'"{name}" ({one.why})' for name, one in new.items() if one.says == STAYS and one.at != _BY_HAND]  # fmt: skip
    out = [f"Left out by itself since last week, because nothing went differently without it: {', '.join(gone)}. Its code can go."] if gone else []  # fmt: skip
    out += [f"Tried and stays: {', '.join(stays)}."] if stays else []
    return f"{' '.join(out)[:260]} See: harness listener texts" if out else ""


def rates(one: Found) -> str:
    (a, x), (b, y) = one.with_, one.without
    return f"{x / 10:.1f} % with it, {y / 10:.1f} % without, {a + b} threads"


def shown(config: paths.HarnessPaths, now: float) -> list[str]:
    said, decided = everywhere(config), decisions(config.state)
    daily, known, trial = each_day(said, now), found(decided), _trial(decided)
    sizes = starts.shown([one.get("starts") for one in said], now)
    if not daily:
        return ["No day is over yet since we count by name.", *sizes]
    out = [f"{sum(words for _, words in daily.values()):,} words a day from us, in the conversations of {len(said)} machines"]  # fmt: skip
    for name, (times, words) in sorted(daily.items(), key=lambda row: -row[1][1]):
        its, one = texts.TEXTS.get(name), known.get(name)
        if name == trial["name"]:
            both = [sum(row["sums"][side][0][0] for row in said if row.get("trial") == trial) for side in (0, 1)]  # fmt: skip
            why = f"every second thread goes without it since {_day(trial['since'])}: {both[0]} with it, {both[1]} without so far"  # fmt: skip
        elif one:
            why = f"{one.says} since {_day(one.at)}, {one.why}: {rates(one)}"
        elif not its:
            why = "has no name yet, so it isn't tried (harness_core/texts.py)"
        elif its.never:
            why = f"never tried, {its.never}"
        elif not its.shows:
            why = "not tried, no step would show whether it helps"
        else:
            why = "not tried yet" if times >= OFTEN else "comes too seldom to be tried"  # fmt: skip
        out.append(f"  {name:<26} {words:>8,} words {times:>7,} times  {why}")
    return [*out, *sizes]
