from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import random
import re
import sqlite3
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import halves, paths
from harness_core.ask import Reply, unavailable
from harness_core.bench import asking, collect, store, sure, wording
from harness_core.errors import HarnessError
from harness_core.history_text import items_of

LEAST: Final = 90
PROJECTS: Final = 3
STRETCH_S: Final = 2 * 3600.0
PACK: Final = 10
NEXT: Final = 6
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


class Answer(NamedTuple):
    points: list[dict[str, Any]]
    tokens: int = 0
    seconds: float = 0.0
    error: str = ""


type Moment = dict[str, Any]
type Part = Callable[[Moment], Mapping[str, Any]]


class Side(NamedTuple):
    moments: int
    spoke_a: int
    spoke_c: int
    points: int
    back: int
    wrong: int
    tokens: float
    seconds: float
    speaks: float | None
    worth: float | None


class Row(NamedTuple):
    project: str
    objections: int
    old: Side
    new: Side
    better: float | None
    between: tuple[float, float] | None
    verdict: str
    differ: int


class Tried(NamedTuple):
    id: str
    sample: int
    rows: list[Row]
    all: Row
    failed: int
    cost: int
    why: str
    kinds: list[tuple[str, int, int, int]]
    about: str = ""


def silent(moment: Moment) -> dict[str, Any]:
    return {"points": []}


def part(name: str) -> Part:
    where, _, function = name.rpartition(":")
    try:
        if where.endswith(".py"):
            spec = importlib.util.spec_from_file_location("bench_part", Path(where).resolve())
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        else:
            module = importlib.import_module(where)
        found = getattr(module, function)
    except (ImportError, AttributeError, ValueError, OSError, AssertionError) as exc:
        raise HarnessError("bench_no_part", detail={"reason": type(exc).__name__}) from None
    return cast(Part, found)


def then(moment: Moment) -> Moment:
    return {name: said for name, said in moment.items() if name not in ("next", "label")}


def _run(job: Part, moment: Moment) -> Answer:
    began = time.monotonic()
    try:
        said = job(then(moment))
        points = items_of([*said.get("points", ())])
        error = str(said.get("error") or "")
        seconds = float(said.get("seconds") or time.monotonic() - began)
        return Answer(points, int(said.get("tokens") or 0), seconds, error)
    except Exception as exc:
        return Answer([], 0, time.monotonic() - began, type(exc).__name__)


def _first(moment: Moment) -> bool:
    stretch = int(moment["at"] // STRETCH_S)
    return halves.with_it("bench", f"{moment['thread']} {stretch}")


type Group = tuple[str, bool]


def _group(one: Moment) -> Group:
    return one["project"], one["label"]["kind"] == "A"


def _fits(one: Moment, at: str, but: str) -> bool:
    there = one.get("label", {}).get("kind") and one["shown"] and one["project"] != but
    return bool(there) and (at == "both" or one["ended"] == (at == "end"))


def real(moments: Iterable[Moment], at: str, but: str = "") -> Counter[Group]:
    return Counter(_group(one) for one in moments if _fits(one, at, but))


def pick(moments: Iterable[Moment], used: Collection[str], most: int, at: str, second: bool, but: str = "") -> list[Moment]:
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

    add(True, most // 2)
    add(False, most)
    return chosen


def _case(point: Mapping[str, Any], later: Sequence[str]) -> str:
    said = "\n".join(f"{name}: {point[name]}" for name in point if name not in ("sure", "came", "quote"))
    return f"THE POINT\n{said}\n\n{_WROTE}\n" + "\n---\n".join(one[:900] for one in later)


def _stands(quote: str, text: str) -> bool:
    said, words = (_SIGNS.sub("", one).lower() for one in (quote, text.rpartition(_WROTE)[2]))
    return len(said) >= 2 and said[:60] in words


def typed() -> dict[str, collect.Words]:
    return collect.typed(paths.resolve(), time.time())[0]


def cases(moments: Iterable[Moment], points: Mapping[str, Sequence[Mapping[str, Any]]], words: Mapping[str, collect.Words]) -> dict[str, str]:
    found: dict[str, str] = {}
    for one in moments:
        mine = words.get(one["thread"], [])
        begin = bisect_left(mine, one["at"] - 1, key=lambda row: row[0])
        later = [text for _, text in mine[begin : begin + NEXT]] or [one["next"]]
        for n, point in enumerate(points.get(one["id"], ())):
            found[f"{one['id']}#{n}"] = _case(point, later)
    return found


def _judge(moments: Sequence[Moment], sides: Mapping[str, dict[str, Answer]]) -> tuple[int, str]:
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
            came = "no"
        for point in points:
            point["came"], point["quote"] = came, quote
    return got.tokens, got.why


type Weights = Mapping[str, float]


def weights(moments: Sequence[Moment], happened: Mapping[Group, int]) -> Weights:
    tried = Counter(map(_group, moments))
    whole = {kind: sum(many for (_, its), many in happened.items() if its is kind) for kind in (True, False)}
    seen = {kind: sum(happened.get(group, 0) for group in tried if group[1] is kind) for kind in (True, False)}
    if any(whole[kind] and not seen[kind] for kind in whole):
        return {}
    return {one["id"]: happened.get(group, 0) / tried[group] * whole[group[1]] / max(1, seen[group[1]]) for one in moments if (group := _group(one))}


def _side(moments: Sequence[Moment], answers: Mapping[str, Answer], of: Weights) -> Side:
    mine = [(_group(one)[1], answers[one["id"]], of.get(one["id"], 1.0)) for one in moments]
    points = [point for _, answer, _ in mine for point in answer.points]
    came = Counter(point["came"] for point in points)
    raised = sum(many * len(answer.points) for _, answer, many in mine)
    back = sum(many * sum(point["came"] in BACK for point in answer.points) for _, answer, many in mine)
    return Side(
        len(mine),
        sum(objects and bool(answer.points) for objects, answer, _ in mine),
        sum(not objects and bool(answer.points) for objects, answer, _ in mine),
        len(points),
        sum(came[one] for one in BACK),
        came["off"],
        sum(answer.tokens for _, answer, _ in mine) / max(1, len(mine)),
        sum(answer.seconds for _, answer, _ in mine) / max(1, len(mine)),
        100 * sum(many for _, answer, many in mine if answer.points) / max(1e-9, sum(many for *_, many in mine)) if of else None,
        100 * back / raised if of and raised else None,
    )


def _kinds(answers: Iterable[Answer]) -> list[tuple[str, int, int, int]]:
    by = defaultdict[str, Counter[str]](Counter)
    for answer in answers:
        for point in answer.points:
            by[str(point.get("kind") or "")[:40]][point["came"]] += 1
    return [(kind, came.total(), sum(came[one] for one in BACK), came["off"]) for kind, came in sorted(by.items()) if kind]


def _worth(answer: Answer) -> int:
    return sum(1 if point["came"] in BACK else -1 for point in answer.points)


def _row(project: str, moments: Sequence[Moment], sides: Mapping[str, dict[str, Answer]], happened: Mapping[Group, int]) -> Row:
    of = weights(moments, happened)
    by = defaultdict[str, list[tuple[float, float]]](list)
    for one in moments:
        many = of.get(one["id"], 1.0)
        gain = _worth(sides["new"][one["id"]]) - _worth(sides["old"][one["id"]])
        by[one["thread"]].append((many * gain, many))
    threads = [(sum(gain for gain, _ in its), sum(many for _, many in its)) for its in by.values()]

    def mean(some: Sequence[tuple[float, float]]) -> float:
        return sum(gain for gain, _ in some) / max(1e-9, sum(many for _, many in some))

    between = sure.drawn(threads, mean) if of else None
    old, new = (_side(moments, sides[name], of) for name in ("old", "new"))
    chance, verdict = sure.signs([gain for gain, _ in threads]), OPEN
    if between and abs(chance) <= sure.CHANCE:
        if between[1] < 0 and chance < 0:
            verdict = WORSE
        elif between[0] > 0 and chance > 0 and new.wrong <= old.wrong:
            verdict = BETTER
    objections = sum(_group(one)[1] for one in moments)
    return Row(project, objections, old, new, mean(threads) if of else None, between, verdict, sum(gain != 0 for gain, _ in threads))


def rule(tried: Tried) -> tuple[bool | None, str]:
    if tried.id.startswith("wording.") and (tried.failed or tried.why):
        return None, "a wording comparison needs two complete sides and a complete judgment"
    up = sum((row.better or 0) > 0 for row in tried.rows)
    worse = sum(row.verdict == WORSE for row in tried.rows)
    size, many = tried.all.new.moments, len(tried.rows)
    if worse or tried.all.verdict == WORSE:
        return False, f"worse in {worse} of {many} projects" if worse else "worse over all projects together"
    if size < LEAST or many < PROJECTS:
        return None, f"{size} moments of {many} projects, and {LEAST} of {PROJECTS} are needed"
    said = f"{tried.all.verdict} over all, {up} of {many} projects gain, old and new differ in {tried.all.differ} threads"
    return True if tried.all.verdict == BETTER and up >= 2 else None, said


def _used(db: sqlite3.Connection, about: str) -> set[str]:
    seen = db.execute("SELECT DISTINCT moment, coalesce(json_extract(t.said, '$[8]'), '') FROM answers a JOIN trials t ON t.id = a.trial WHERE t.sample = 2")
    return {str(one) for one, its in seen if about in ("", its) or not its}


def run(
    state: Path,
    new: str,
    old: str = "",
    most: int = LEAST + 6,
    at: str = "both",
    second: bool = False,
    but: str = "",
    about: str = "",
    pair: tuple[str, str] | None = None,
) -> Tried:
    if pair:
        if old:
            raise HarnessError("bench_bad_wording")
        if unavailable(paths.resolve()):
            raise HarnessError("bench_judge_held")
        wording.require_lead(state)
    jobs = {"old": part(new)} if pair else {"old": part(old) if old else silent, "new": part(new)}
    proposal = None
    with store.writing(state) as db:
        used = _used(db, about)
        if pair:
            proposal, ids = wording.prepare(state, db, pair, new, about, at, but, second, time.time())
        else:
            ids = [str(row[0]) for row in db.execute("SELECT id FROM moments WHERE kind <> ''")]
        all_ = store.moments(db, ids)
        moments, happened = pick(all_, used, most, at, second, but), real(all_, at, but)
    if not moments:
        raise HarnessError("bench_no_moments")
    if pair and (len(moments) < LEAST or len({one["project"] for one in moments}) < PROJECTS):
        raise HarnessError("bench_too_few")
    order = [(side, one) for one in moments for side in jobs]
    sides: dict[str, dict[str, Answer]] = {"old": {}, "new": {}}

    def job(what: tuple[str, Moment]) -> Reply:
        side, moment = what
        answer = _run(jobs[side], moment)
        sides[side][moment["id"]] = answer
        if pair:
            points = [point | {"do": pair[1]} if point.get("do") == pair[0] else dict(point) for point in answer.points]
            sides["new"][moment["id"]] = answer._replace(points=points)
        return Reply(None, "", 0, 0, 0)

    asking.each(job, order)
    whole = [one for one in moments if not any(sides[side][one["id"]].error for side in sides)]
    errors = Counter(answer.error for answers in sides.values() for answer in answers.values() if answer.error)
    cost, why = _judge(whole, sides)
    if pair and why and unavailable(paths.resolve()):
        raise HarnessError("bench_judge_held")
    judged = [one for one in whole if all(point["came"] for side in sides for point in sides[side][one["id"]].points)]
    by = defaultdict[str, list[Moment]](list)
    for one in judged:
        by[one["project"]].append(one)
    rows = [_row(project, some, sides, {group: many for group, many in happened.items() if group[0] == project}) for project, some in sorted(by.items())]
    name = re.sub(r"\W+", "-", new.rpartition("/")[2].removesuffix(".py")).strip("-")
    id_ = proposal.id if proposal else f"{name}-{time.strftime('%m%d-%H%M%S')}-{1 + second}"
    said = "; ".join(filter(None, (*errors, why)))
    tried = Tried(
        id_,
        1 + second,
        rows,
        _row("all", judged, sides, happened),
        len(moments) - len(judged),
        cost,
        said,
        _kinds(sides["new"][one["id"]] for one in judged),
        about,
    )
    answers_ = [
        (side, one, json.dumps(answer.points), answer.tokens, answer.seconds, answer.error)
        for side, answers in sides.items()
        for one, answer in answers.items()
    ]
    with store.writing(state) as db:
        now, result = time.time(), json.dumps(tried)
        if proposal and db.execute("SELECT 1 FROM trials WHERE id = ?", (id_,)).fetchone():
            raise HarnessError("bench_already_tried")
        if proposal and second and not _used(db, about).isdisjoint(sides["new"]):
            raise HarnessError("bench_sample_taken")
        db.execute("INSERT INTO trials(id, part, sample, at, said) VALUES (?, ?, ?, ?, ?)", (id_, new, 1 + second, now, result))
        db.execute(
            """INSERT INTO answers(trial, side, moment, points, tokens, seconds, error)
               SELECT ?, value ->> 0, value ->> 1, value ->> 2, value ->> 3, value ->> 4, value ->> 5 FROM json_each(?)""",
            (id_, json.dumps(answers_)),
        )
        if proposal:
            passed, reason = rule(tried)
            wording.tried(state, proposal, now, reason if passed else "", result)
    return tried
