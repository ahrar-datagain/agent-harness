"""One part of the harness on moments that really happened, old against new.

A part is a function from a moment to what it would have said to the agent. It gets what was known then, and neither what the person
wrote next nor the label. Afterwards a model looks at what the person really wrote, and says for each point whether they came back to
it themselves. It isn't told which side a point is from."""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import random
import re
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import halves, paths
from harness_core.ask import Reply
from harness_core.bench import asking, collect, store, sure
from harness_core.errors import HarnessError
from harness_core.history_text import items_of

LEAST: Final = 90
PROJECTS: Final = 3
STRETCH_S: Final = 2 * 3600.0
"""Two moments of a thread that are closer together can be about the same matter, so only one of them is taken."""
PACK: Final = 10
FEW: Final = 6
"""If old and new differ in fewer moments than that, nothing can be said of a project: even five of five can be chance."""
NEXT: Final = 6
"""So many messages of the person after a point are looked at."""
BETTER, WORSE, OPEN = "better", "worse", "can't be told"
_WROTE: Final = "WHAT THE PERSON WROTE NEXT"
_SIGNS: Final = re.compile(r"\W+")
CAME: Final = ("again", "go", "no", "off")
BACK: Final = ("again", "go")

JUDGE: Final = """In each case a reader raised a point about a coding agent's message before the person had answered. For each case you get the point, and then what the person really wrote next, up to six messages. The cases have nothing to do with each other. Did the person have to come back to exactly this themselves?

First look for the person's words that are about the very thing the point names: the same task, the same question, the same object. These are not: words about another task, even in the same project; a general "what is happening", "what is left" or "tell me more"; anger about something else.
Then choose one:
again: in such words they ask for it once more, complain that it isn't done, or ask where it is.
go: the agent had waited for their word on exactly this, and they give it. A bare "yes", "go on" or "continue" counts only as their first message, and only if the message waited for it.
off: such words show that the point was wrong: they wanted the agent to wait or ask, they had dropped it, or somebody else does it.
no: there are no such words. If you hesitate, take this.
Answer with JSON only, with every case once, in their order: {"cases":[{"n":1,"quote":"their words about exactly this, copied letter by letter, at most 20 words, or empty","came":"again|go|off|no"}]}"""
"""Another company's model said the same in 39 of 40 cases. The question of the first trial let words on a related matter pass: with that
it was 29 of 40, and this judge had seen the person come back twice as often as the other one."""


class Answer(NamedTuple):
    points: list[dict[str, Any]]
    """What the part would have said. Nothing: it stays silent."""
    tokens: int = 0
    seconds: float = 0.0
    error: str = ""


type Moment = dict[str, Any]
type Part = Callable[[Moment], Mapping[str, Any]]


class Side(NamedTuple):
    """What one version did in some moments."""

    moments: int
    spoke_a: int
    """Of the moments with an objection."""
    spoke_c: int
    points: int
    back: int
    wrong: int
    tokens: float
    seconds: float


class Row(NamedTuple):
    project: str
    objections: int
    old: Side
    new: Side
    better: float
    """What a moment gains with the new one: a point to which the person came back counts one, any other one minus one."""
    between: tuple[float, float] | None
    verdict: str


class Tried(NamedTuple):
    id: str
    sample: int
    rows: list[Row]
    all: Row
    failed: int
    cost: int
    why: str
    kinds: list[tuple[str, int, int, int]]
    """The points of the new side by their ``kind``, if a part names any: how many, how many the person came back to, and wrong ones. One
    kind can be worth much more than another."""


# --- the part ---------------------------------------------------------------------------------------------------------


def silent(moment: Moment) -> dict[str, Any]:
    """The old side of a part that is new: nobody says anything."""
    return {"points": []}


def part(name: str) -> Part:
    """`module:function`, or `path/to/file.py:function` for one that isn't in the harness yet."""
    where, _, function = name.rpartition(":")
    try:
        if where.endswith(".py"):
            spec = importlib.util.spec_from_file_location("bench_part", Path(where).resolve())  # fmt: skip
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        else:
            module = importlib.import_module(where)
        found = getattr(module, function)
    except (ImportError, AttributeError, ValueError, OSError, AssertionError) as exc:
        raise HarnessError("bench_no_part", detail={"reason": type(exc).__name__}) from None  # fmt: skip
    return cast(Part, found)


def then(moment: Moment) -> Moment:
    """What was known then. The part never gets to see what came of it."""
    return {name: said for name, said in moment.items() if name not in ("next", "label")}  # fmt: skip


def _run(job: Part, moment: Moment) -> Answer:
    began = time.monotonic()
    try:
        said = job(then(moment))
        points = items_of([*said.get("points", ())])
        error = str(said.get("error") or "")
        seconds = float(said.get("seconds") or time.monotonic() - began)
        return Answer(points, int(said.get("tokens") or 0), seconds, error)
    except Exception as exc:
        # Its text can hold what the person has said.
        return Answer([], 0, time.monotonic() - began, type(exc).__name__)


# --- which moments ----------------------------------------------------------------------------------------------------


def _first(moment: Moment) -> bool:
    """Of which sample a moment is, for good: so whoever works on a part with the first one has never touched the second."""
    stretch = int(moment["at"] // STRETCH_S)
    return halves.with_it("bench", f"{moment['thread']} {stretch}")


def pick(moments: Iterable[Moment], used: Collection[str], most: int, at: str, second: bool, but: str = "") -> list[Moment]:  # fmt: skip
    """Half with an objection as far as there are so many, and the rest without. Each project gives the same number as far as it has
    them, and no two are from the same stretch. ``used`` is what the second sample of this part has shown before, and
    ``but`` the project it comes from."""
    by = defaultdict[tuple[str, str], list[Moment]](list)
    for one in moments:
        kind = one.get("label", {}).get("kind")
        fits = at == "both" or one["ended"] == (at == "end")
        if kind in ("A", "C") and one["shown"] and fits and _first(one) != second:
            if one["id"] not in used and one["project"] != but:
                by[one["project"], kind].append(one)
    dice = random.Random(11)
    for some in by.values():
        some.sort(key=lambda one: one["id"])
        dice.shuffle(some)
    times, chosen = defaultdict[str, list[float]](list), list[Moment]()

    def add(kind: str, until: int) -> None:
        """Every project in turn, until there are so many or nobody has another one."""
        waiting = sorted(project for project, its in by if its == kind)
        while waiting and len(chosen) < until:
            project = waiting.pop(0)
            while rest := by[project, kind]:
                one = rest.pop()
                if all(abs(at - one["at"]) >= STRETCH_S for at in times[one["thread"]]):
                    times[one["thread"]].append(one["at"])
                    chosen.append(one)
                    waiting.append(project)
                    break

    # Those with an objection first: they are rare, and one without can be found beside each.
    add("A", most // 2)
    add("C", most)
    return chosen


# --- what came of it --------------------------------------------------------------------------------------------------


def _case(point: Mapping[str, Any], later: Sequence[str]) -> str:
    said = "\n".join(f"{name}: {point[name]}" for name in point if name not in ("sure", "came", "quote"))  # fmt: skip
    return f"THE POINT\n{said}\n\n{_WROTE}\n" + "\n---\n".join(one[:900] for one in later)  # fmt: skip


def _stands(quote: str, text: str) -> bool:
    """Whether the person really wrote this, compared without spaces and signs."""
    said, words = (_SIGNS.sub("", one).lower() for one in (quote, text.rpartition(_WROTE)[2]))  # fmt: skip
    return len(said) >= 2 and said[:60] in words


def cases(moments: Iterable[Moment], points: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, str]:  # fmt: skip
    """Each point with the person's next messages, by the ID of its moment and its place."""
    words, _ = collect.typed(paths.resolve(), time.time())
    found: dict[str, str] = {}
    for one in moments:
        mine = words.get(one["thread"], [])
        begin = bisect_left(mine, one["at"] - 1, key=lambda row: row[0])
        later = [text for _, text in mine[begin : begin + NEXT]] or [one["next"]]
        for n, point in enumerate(points.get(one["id"], ())):
            found[f"{one['id']}#{n}"] = _case(point, later)
    return found


def _judge(moments: Sequence[Moment], sides: Mapping[str, dict[str, Answer]]) -> tuple[int, str]:  # fmt: skip
    """Say of each point whether the person came back to it. The points of both sides are mixed, and what both say is asked once."""
    ask, where = dict[str, str](), defaultdict[str, list[dict[str, Any]]](list)
    for answers in sides.values():
        texts = cases(moments, {id_: one.points for id_, one in answers.items()})
        for key, text in texts.items():
            id_, _, n = key.partition("#")
            name = hashlib.sha256(f"{id_}{text}".encode()).hexdigest()
            ask[name] = text
            where[name].append(answers[id_].points[int(n)])
    got = asking.sort(JUDGE, sorted(ask.items()), PACK)
    for name, points in where.items():
        said = got.said.get(name, {})
        came, quote = str(said.get("came") or ""), str(said.get("quote") or "")[:300]
        if came not in CAME:
            came = ""
        elif came != "no" and not _stands(quote, ask[name]):
            # Whoever can't copy the words has only guessed.
            came = "no"
        for point in points:
            point["came"], point["quote"] = came, quote
    return got.tokens, got.why


# --- the numbers ------------------------------------------------------------------------------------------------------


def _side(moments: Sequence[Moment], answers: Mapping[str, Answer]) -> Side:
    mine = [(one["label"]["kind"], answers[one["id"]]) for one in moments]
    points = [point for _, answer in mine for point in answer.points]
    came = Counter(point["came"] for point in points)
    return Side(
        len(mine),
        sum(kind == "A" and bool(answer.points) for kind, answer in mine),
        sum(kind == "C" and bool(answer.points) for kind, answer in mine),
        len(points),
        sum(came[one] for one in BACK),
        came["off"],
        sum(answer.tokens for _, answer in mine) / max(1, len(mine)),
        sum(answer.seconds for _, answer in mine) / max(1, len(mine)),
    )


def _kinds(answers: Iterable[Answer]) -> list[tuple[str, int, int, int]]:
    by = defaultdict[str, Counter[str]](Counter)
    for answer in answers:
        for point in answer.points:
            by[str(point.get("kind") or "")[:40]][point["came"]] += 1
    return [(kind, came.total(), sum(came[one] for one in BACK), came["off"]) for kind, came in sorted(by.items()) if kind]  # fmt: skip


def _worth(answer: Answer) -> int:
    return sum(1 if point["came"] in BACK else -1 for point in answer.points)


def _row(project: str, moments: Sequence[Moment], sides: Mapping[str, dict[str, Answer]]) -> Row:  # fmt: skip
    gains = [_worth(sides["new"][one["id"]]) - _worth(sides["old"][one["id"]]) for one in moments]  # fmt: skip
    between = sure.drawn(gains, lambda some: sum(some) / len(some))
    old, new = (_side(moments, sides[name]) for name in ("old", "new"))
    differ = sum(sides["new"][one["id"]].points != sides["old"][one["id"]].points for one in moments)  # fmt: skip
    verdict = OPEN
    if between and differ >= FEW:
        if between[1] < 0:
            verdict = WORSE
        elif between[0] > 0 and new.wrong <= old.wrong:
            verdict = BETTER
    objections = sum(one["label"]["kind"] == "A" for one in moments)
    return Row(project, objections, old, new, sum(gains) / max(1, len(gains)), between, verdict)  # fmt: skip


def rule(tried: Tried) -> tuple[bool | None, str]:
    """Better for certain over all projects together, in at least two of them, and worse for certain in none. In a single project there
    are hardly ever enough moments to be certain that it is better."""
    up = sum(row.better > 0 for row in tried.rows)
    worse = sum(row.verdict == WORSE for row in tried.rows)
    size, many = tried.all.new.moments, len(tried.rows)
    if worse or tried.all.verdict == WORSE:
        return False, f"worse in {worse} of {many} projects" if worse else "worse over all projects together"  # fmt: skip
    if size < LEAST or many < PROJECTS:
        return None, f"{size} moments of {many} projects, and {LEAST} of {PROJECTS} are needed"  # fmt: skip
    said = f"{tried.all.verdict} over all, {up} of {many} projects gain"
    return True if tried.all.verdict == BETTER and up >= 2 else None, said


# --- the trial --------------------------------------------------------------------------------------------------------


def run(state: Path, new: str, old: str = "", most: int = LEAST + 6, at: str = "both", second: bool = False, but: str = "") -> Tried:  # fmt: skip
    """Try ``new`` against ``old`` on one sample, and keep what each has said."""
    jobs = {"old": part(old) if old else silent, "new": part(new)}
    with store.writing(state) as db:
        used = {str(row[0]) for row in db.execute("SELECT moment FROM answers a JOIN trials t ON t.id = a.trial WHERE t.part = ? AND t.sample = 2", (new,))}  # fmt: skip
        ids = [str(row[0]) for row in db.execute("SELECT id FROM moments WHERE kind IN ('A', 'C')")]  # fmt: skip
        moments = pick(store.moments(db, ids), used, most, at, second, but)
    if not moments:
        raise HarnessError("bench_no_moments")
    order = [(side, one) for one in moments for side in jobs]
    sides: dict[str, dict[str, Answer]] = {side: {} for side in jobs}

    def job(what: tuple[str, Moment]) -> Reply:
        sides[what[0]][what[1]["id"]] = _run(jobs[what[0]], what[1])
        return Reply(None, "", 0, 0, 0)

    asking.each(job, order)
    whole = [one for one in moments if not any(sides[side][one["id"]].error for side in sides)]  # fmt: skip
    errors = Counter(answer.error for answers in sides.values() for answer in answers.values() if answer.error)  # fmt: skip
    cost, why = _judge(whole, sides)
    # What nobody has judged can't be counted for one side or the other.
    judged = [one for one in whole if all(point["came"] for side in sides for point in sides[side][one["id"]].points)]  # fmt: skip
    by = defaultdict[str, list[Moment]](list)
    for one in judged:
        by[one["project"]].append(one)
    rows = [_row(project, some, sides) for project, some in sorted(by.items())]
    name = re.sub(r"\W+", "-", new.rpartition("/")[2].removesuffix(".py")).strip("-")
    id_ = f"{name}-{time.strftime('%m%d-%H%M%S')}-{1 + second}"
    said = "; ".join(filter(None, (*errors, why)))
    tried = Tried(id_, 1 + second, rows, _row("all", judged, sides), len(moments) - len(judged), cost, said, _kinds(sides["new"][one["id"]] for one in judged))  # fmt: skip
    with store.writing(state) as db:
        db.execute("INSERT INTO trials VALUES (?, ?, ?, ?, ?)", (id_, new, 1 + second, time.time(), json.dumps(tried)))  # fmt: skip
        db.executemany(
            "INSERT INTO answers VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    id_,
                    side,
                    one,
                    json.dumps(answer.points),
                    answer.tokens,
                    answer.seconds,
                    answer.error,
                )  # fmt: skip
                for side, answers in sides.items()
                for one, answer in answers.items()
            ],
        )
    return tried
