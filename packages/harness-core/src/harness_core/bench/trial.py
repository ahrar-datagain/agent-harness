"""One part of the harness on moments that really happened, old against new.

A part is a function from a moment to what it would have said to the agent. It gets what was known then, and neither what the person
wrote next nor the label. Afterwards a model looks at what the person really wrote, and says for each point whether they came back to
it themselves. It isn't told which side a point is from.

A sample has as many moments with an objection as there are, because they are rare. In the result each counts as often as moments like it
really happen in its project, and a thread is one case, however many moments it has given: what one person writes in one thread hangs
together."""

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
    """Of those without one."""
    points: int
    back: int
    wrong: int
    tokens: float
    seconds: float
    speaks: float | None
    """In so many of 100 moments, each counted as often as such ones happen. Nothing if nobody can say how often that is."""
    worth: float | None
    """And of 100 points that it raises then, the person came back to so many."""


class Row(NamedTuple):
    project: str
    objections: int
    old: Side
    new: Side
    better: float | None
    """What a moment gains with the new one, each counted as often as such ones happen: a point to which the person came back counts one, any
    other one minus one. Nothing if of one kind of moment none was tried: then nobody knows it, and it can count for no side."""
    between: tuple[float, float] | None
    verdict: str
    differ: int
    """In so many threads old and new were worth something else. Fewer than six can't tell anything."""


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
    about: str = ""
    """What the part is for. A second sample counts as seen by every part that is for the same, whatever it is called."""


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


type Group = tuple[str, bool]
"""A project, and whether the person objected."""


def _group(one: Moment) -> Group:
    return one["project"], one["label"]["kind"] == "A"


def _fits(one: Moment, at: str, but: str) -> bool:
    there = one.get("label", {}).get("kind") and one["shown"] and one["project"] != but
    return bool(there) and (at == "both" or one["ended"] == (at == "end"))


def real(moments: Iterable[Moment], at: str, but: str = "") -> Counter[Group]:
    """How often moments of each group really happened, in both samples together."""
    return Counter(_group(one) for one in moments if _fits(one, at, but))


def pick(moments: Iterable[Moment], used: Collection[str], most: int, at: str, second: bool, but: str = "") -> list[Moment]:  # fmt: skip
    """Half with an objection as far as there are so many, and the rest without one about the course. Each project gives the same number as far as it has
    them, and no two are from the same stretch. ``used`` is what of the second sample was seen before, and ``but`` the
    project the part comes from."""
    by = defaultdict[Group, list[Moment]](list)
    for one in moments:
        if _fits(one, at, but) and _first(one) != second and one["id"] not in used:
            by[_group(one)].append(one)
    dice = random.Random(11)
    for some in by.values():
        some.sort(key=lambda one: one["id"])
        dice.shuffle(some)
    times, chosen = defaultdict[str, list[float]](list), list[Moment]()

    def add(kind: bool, until: int) -> None:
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
    add(True, most // 2)
    add(False, most)
    return chosen


# --- what came of it --------------------------------------------------------------------------------------------------


def _case(point: Mapping[str, Any], later: Sequence[str]) -> str:
    said = "\n".join(f"{name}: {point[name]}" for name in point if name not in ("sure", "came", "quote"))  # fmt: skip
    return f"THE POINT\n{said}\n\n{_WROTE}\n" + "\n---\n".join(one[:900] for one in later)  # fmt: skip


def _stands(quote: str, text: str) -> bool:
    """Whether the person really wrote this, compared without spaces and signs."""
    said, words = (_SIGNS.sub("", one).lower() for one in (quote, text.rpartition(_WROTE)[2]))  # fmt: skip
    return len(said) >= 2 and said[:60] in words


def typed() -> dict[str, collect.Words]:
    """What people have typed, as it is now. Asked once for a whole trial: a word that comes while it runs would reach one side only."""
    return collect.typed(paths.resolve(), time.time())[0]


def cases(moments: Iterable[Moment], points: Mapping[str, Sequence[Mapping[str, Any]]], words: Mapping[str, collect.Words]) -> dict[str, str]:  # fmt: skip
    """Each point with the person's next messages, by the ID of its moment and its place."""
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
    words = typed()
    for answers in sides.values():
        texts = cases(moments, {id_: one.points for id_, one in answers.items()}, words)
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


type Weights = Mapping[str, float]
"""By the ID of a moment: for how many like it that one stands."""


def weights(moments: Sequence[Moment], happened: Mapping[Group, int]) -> Weights:
    """Each moment stands for as many as there really were of its group, divided by how many of them were tried. A project of which none was
    tried is spoken for by the others with the same kind of moment. Empty if one of the two kinds is missing altogether."""
    tried = Counter(map(_group, moments))
    whole = {kind: sum(many for (_, its), many in happened.items() if its is kind) for kind in (True, False)}  # fmt: skip
    seen = {kind: sum(happened.get(group, 0) for group in tried if group[1] is kind) for kind in (True, False)}  # fmt: skip
    if any(whole[kind] and not seen[kind] for kind in whole):
        return {}
    return {one["id"]: happened.get(group, 0) / tried[group] * whole[group[1]] / max(1, seen[group[1]]) for one in moments if (group := _group(one))}  # fmt: skip


def _side(
    moments: Sequence[Moment], answers: Mapping[str, Answer], of: Weights
) -> Side:
    mine = [(_group(one)[1], answers[one["id"]], of.get(one["id"], 1.0)) for one in moments]  # fmt: skip
    points = [point for _, answer, _ in mine for point in answer.points]
    came = Counter(point["came"] for point in points)
    raised = sum(many * len(answer.points) for _, answer, many in mine)
    back = sum(many * sum(point["came"] in BACK for point in answer.points) for _, answer, many in mine)  # fmt: skip
    return Side(
        len(mine),
        sum(objects and bool(answer.points) for objects, answer, _ in mine),
        sum(not objects and bool(answer.points) for objects, answer, _ in mine),
        len(points),
        sum(came[one] for one in BACK),
        came["off"],
        sum(answer.tokens for _, answer, _ in mine) / max(1, len(mine)),
        sum(answer.seconds for _, answer, _ in mine) / max(1, len(mine)),
        100
        * sum(many for _, answer, many in mine if answer.points)
        / max(1e-9, sum(many for *_, many in mine))
        if of
        else None,  # fmt: skip
        100 * back / raised if of and raised else None,
    )


def _kinds(answers: Iterable[Answer]) -> list[tuple[str, int, int, int]]:
    by = defaultdict[str, Counter[str]](Counter)
    for answer in answers:
        for point in answer.points:
            by[str(point.get("kind") or "")[:40]][point["came"]] += 1
    return [(kind, came.total(), sum(came[one] for one in BACK), came["off"]) for kind, came in sorted(by.items()) if kind]  # fmt: skip


def _worth(answer: Answer) -> int:
    return sum(1 if point["came"] in BACK else -1 for point in answer.points)


def _row(project: str, moments: Sequence[Moment], sides: Mapping[str, dict[str, Answer]], happened: Mapping[Group, int]) -> Row:  # fmt: skip
    of = weights(moments, happened)
    by = defaultdict[str, list[tuple[float, float]]](list)
    for one in moments:
        many = of.get(one["id"], 1.0)
        gain = _worth(sides["new"][one["id"]]) - _worth(sides["old"][one["id"]])
        by[one["thread"]].append((many * gain, many))
    threads = [(sum(gain for gain, _ in its), sum(many for _, many in its)) for its in by.values()]  # fmt: skip

    def mean(some: Sequence[tuple[float, float]]) -> float:
        return sum(gain for gain, _ in some) / max(1e-9, sum(many for _, many in some))

    # Of a kind of moment that nobody has tried nothing is known, so nothing is known of the part either.
    between = sure.drawn(threads, mean) if of else None
    old, new = (_side(moments, sides[name], of) for name in ("old", "new"))
    chance, verdict = sure.signs([gain for gain, _ in threads]), OPEN
    if between and abs(chance) <= sure.CHANCE:
        if between[1] < 0 and chance < 0:
            verdict = WORSE
        elif between[0] > 0 and chance > 0 and new.wrong <= old.wrong:
            verdict = BETTER
    objections = sum(_group(one)[1] for one in moments)
    return Row(project, objections, old, new, mean(threads) if of else None, between, verdict, sum(gain != 0 for gain, _ in threads))  # fmt: skip


def rule(tried: Tried) -> tuple[bool | None, str]:
    """Better for certain over all projects together, in at least two of them, and worse for certain in none. In a single project there
    are hardly ever enough moments to be certain that it is better."""
    up = sum((row.better or 0) > 0 for row in tried.rows)
    worse = sum(row.verdict == WORSE for row in tried.rows)
    size, many = tried.all.new.moments, len(tried.rows)
    if worse or tried.all.verdict == WORSE:
        return False, f"worse in {worse} of {many} projects" if worse else "worse over all projects together"  # fmt: skip
    if size < LEAST or many < PROJECTS:
        return None, f"{size} moments of {many} projects, and {LEAST} of {PROJECTS} are needed"  # fmt: skip
    said = f"{tried.all.verdict} over all, {up} of {many} projects gain, old and new differ in {tried.all.differ} threads"  # fmt: skip
    return True if tried.all.verdict == BETTER and up >= 2 else None, said


# --- the trial --------------------------------------------------------------------------------------------------------


def run(state: Path, new: str, old: str = "", most: int = LEAST + 6, at: str = "both", second: bool = False, but: str = "", about: str = "") -> Tried:  # fmt: skip
    """Try ``new`` against ``old`` on one sample, and keep what each has said. Whatever of the second sample any trial has seen is used up, also
    under another name or from another file, unless both have said what they are ``about`` and it isn't the same."""
    jobs = {"old": part(old) if old else silent, "new": part(new)}
    with store.writing(state) as db:
        seen = db.execute("SELECT DISTINCT moment, coalesce(json_extract(t.said, '$[8]'), '') FROM answers a JOIN trials t ON t.id = a.trial WHERE t.sample = 2")  # fmt: skip
        used = {str(one) for one, its in seen if about in ("", its) or not its}
        ids = [str(row[0]) for row in db.execute("SELECT id FROM moments WHERE kind <> ''")]  # fmt: skip
        all_ = store.moments(db, ids)
        moments, happened = pick(all_, used, most, at, second, but), real(all_, at, but)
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
    rows = [_row(project, some, sides, {group: many for group, many in happened.items() if group[0] == project}) for project, some in sorted(by.items())]  # fmt: skip
    name = re.sub(r"\W+", "-", new.rpartition("/")[2].removesuffix(".py")).strip("-")
    id_ = f"{name}-{time.strftime('%m%d-%H%M%S')}-{1 + second}"
    said = "; ".join(filter(None, (*errors, why)))
    tried = Tried(id_, 1 + second, rows, _row("all", judged, sides, happened), len(moments) - len(judged), cost, said, _kinds(sides["new"][one["id"]] for one in judged), about)  # fmt: skip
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
