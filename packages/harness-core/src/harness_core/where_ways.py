"""The ways through a program: which of its steps (`where_steps`) hang together, and in which order.

What makes one way out of several steps is the data that they hand on. Whoever makes what another one needs comes before it. That is
counted for each two tables over all steps: if those who write comments read the page they stand on, and those who write a page never
read a comment, the page comes first. So no single step decides, and no model is asked for the order."""

import math
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from itertools import combinations
from typing import Final, NamedTuple

from harness_core import where_map, where_parts
from harness_core.where_facts import CHANGES, MAKES, READS, REMOVES
from harness_core.where_steps import CALL, EVENT, INSIDE, PAGE, ROUTE, Link, Step

MOST: Final = 8
"""So many steps a way has at most. A person can't take in more, and the others are in the graph all the same."""
FEWEST: Final = 3
MAYBE, ALSO = 18, 5
"""From so many of its own steps a way is chosen, and from so many of others."""
_LOOKS: Final = 2
"""So many steps of a way only look at something."""
_SHARE: Final = 0.1
"""What holds more than this share of everything is several ways: nobody can tell them from the weightiest doors in it."""
MANY: Final = 20
"""So many can be ways at most. Whoever tells them leaves out what is none."""
WRITES: Final = (MAKES, CHANGES, REMOVES)
_CLEAR: Final = 0.25
_FINE: Final = (1.0, 1.2, 1.4, 1.7, 2.0, 2.5, 3.0, 4.0)
_ONLY_LOOKS: Final = 0.3
"""Whoever asks an address with GET wants to see something. What is written on the way there isn't what they came for."""


_ALIKE: Final = 0.3
"""How much a common word in two names counts beside what is handed on between them."""


_SAYS: Final = 0.3
"""With less than this between two of the data nobody can say which of them comes first."""


class Deed(NamedTuple):
    """One thing that is done with data, whichever door somebody comes in by."""

    doors: list[Step]
    """The one that is used most comes first."""
    what: str
    data: str
    worth: float
    writes: frozenset[str]
    reads: frozenset[str]
    makes: frozenset[str]
    uses: int
    """So many steps lead here."""


class Way(NamedTuple):
    data: list[str]
    """What it is about, in the order in which it comes to be."""
    deeds: list[Deed]
    all_: list[Deed]
    worth: float
    maybe: list[Deed]
    """What the steps can be chosen from, the weightiest first. Some of it belongs to another way and is needed on this one too."""
    at: dict[str, int]


def _telling(steps: Sequence[Step], whats: Collection[str]) -> dict[str, float]:
    """How much it says that a step does this with some data: the fewer do it, the more."""
    many = Counter(one for step in steps for one in {one for what in whats for one, w in step.does[what].items() if w > _CLEAR})  # fmt: skip
    whole = math.log(max(len(steps), 3))
    return {one: math.log(max(len(steps), 3) / n) / whole for one, n in many.items()}


def _looks(step: Step) -> bool:
    return step.kind == ROUTE and step.label.startswith(("GET ", "HEAD ", "OPTIONS "))


def _named(label: str, one: str) -> float:
    """Whether the code itself calls the door after this data: `/lists/{id}/find/start` is about the lists, and not about what is started."""
    said = {word.removesuffix("s") for word in re.split(r"[^a-z0-9]+", where_map.apart(label).lower()) if len(word) > 2}  # fmt: skip
    of = [word.removesuffix("s") for word in re.split(r"[^a-z0-9]+", where_map.apart(one).lower()) if len(word) > 2]  # fmt: skip
    return 1 + sum(any(word == other or len(word) > 4 and other.startswith(word) for other in said) for word in of) / max(len(of), 1)  # fmt: skip


def _about(step: Step) -> str:
    """The data that it only reads, if its name says that and nothing of what it writes."""
    if any(_named(step.label, one) > 1 for what in WRITES for one, w in step.does[what].items() if w > _CLEAR):  # fmt: skip
        return ""
    much, one = max(((_named(step.label, one), one) for one, w in step.does[READS].items() if w > _CLEAR), default=(1.0, ""))  # fmt: skip
    return one if much > 1.4 else ""


def deeds(steps: Sequence[Step], links: Sequence[Link]) -> list[Deed]:
    """What each step is there for, and which of them do the same."""
    writes, reads = _telling(steps, WRITES), _telling(steps, (READS,))
    demand = Counter(one for step in steps for one, w in step.does[READS].items() if w > _CLEAR)  # fmt: skip
    callers = Counter(link.b for link in links)
    found: dict[int, list[tuple[float, bool, Step]]] = defaultdict(list)
    about: dict[int, str] = {}
    for step in steps:
        only = _ONLY_LOOKS if _looks(step) else 1.0
        some = [(w * writes.get(one, 1.0) * only * _named(step.label, one), step.by[what, one]) for what in WRITES for one, w in step.does[what].items()]  # fmt: skip
        best, looks = max(some, default=(0.0, 0)), False
        if best[0] < 0.2:
            seen = [(w * reads.get(one, 1.0) * _named(step.label, one), step.by[READS, one]) for one, w in step.does[READS].items()]  # fmt: skip
            if (other := max(seen, default=(0.0, 0)))[0] > 0.5 * best[0]:
                best, looks = other, True
        elif not looks and (named := _about(step)) and not _looks(step):
            # It starts something that many start, and its own name says for what.
            about[-step.place - 1] = named
            best = best[0], -step.place - 1
        if best[0] > 0.05:
            found[best[1]].append((best[0], looks, step))
    all_: list[Deed] = []
    for place, some in found.items():
        some.sort(key=lambda row: (row[2].kind in (CALL, EVENT), -callers[row[2].key], -row[0], row[2].key))  # fmt: skip
        doors, looks = [step for *_, step in some], all(looks for _, looks, _ in some)
        does: dict[str, dict[str, float]] = {what: {} for what in (*WRITES, READS)}
        for what, row in does.items():
            for step in doors:
                # What only one of several doors does isn't what they have in common.
                for one, w in step.does[what].items():
                    row[one] = row.get(one, 0.0) + w / len(doors)
        high = max((w for what in WRITES for w in does[what].values()), default=0.0)

        def rank(what: str, one: str, w: float) -> float:
            """What was made here and what many need is what it's there for."""
            much = w * w * math.log(2 + demand[one]) * _named(doors[0].label, one)
            # What many change for many reasons, such as the settings of a customer, says little about why somebody came.
            return much * 1.6 if what == MAKES else much * (0.2 + writes.get(one, 1.0) ** 2)  # fmt: skip

        if looks or not high:
            kinds = [(w * w * reads.get(one, 1.0) * math.log(2 + demand[one]) * _named(doors[0].label, one), READS, one) for one, w in does[READS].items()]  # fmt: skip
        else:
            kinds = [(rank(what, one, w), what, one) for what in WRITES for one, w in does[what].items() if w >= 0.5 * high]  # fmt: skip
        _, what, one = (0.0, CHANGES, about[place]) if place in about else max(kinds)
        clear = {what: frozenset(one for one, w in row.items() if w > _CLEAR) for what, row in does.items()}  # fmt: skip
        wrote = frozenset[str]() if looks else clear[MAKES] | clear[CHANGES] | clear[REMOVES]  # fmt: skip
        all_.append(Deed(doors, what, one, max(w for w, *_ in some), wrote, clear[READS], frozenset() if looks else clear[MAKES], sum(callers[step.key] for step in doors)))  # fmt: skip
    return all_


def _hang(all_: Sequence[Deed]) -> tuple[where_parts.Links, dict[tuple[str, str], float], Counter[str]]:  # fmt: skip
    """How much each two of the data have to do with each other, how much one needs another one before it, and how many need each."""
    demand = Counter(one for deed in all_ for one in deed.reads - deed.makes)
    many = Counter(one for deed in all_ for one in deed.writes)
    whole = max(len(all_), 3)

    def tells(of: Counter[str], one: str) -> float:
        return math.log(whole / max(of[one], 1)) / math.log(whole)

    links: where_parts.Links = defaultdict(float)
    needs: dict[tuple[str, str], float] = defaultdict(float)
    for deed in all_:
        if deed.what == READS:
            continue
        for one in deed.reads - {deed.data}:
            links[deed.data, one] += deed.worth * tells(demand, one) ** 2
        for one in deed.writes - {deed.data}:
            links[deed.data, one] += deed.worth * tells(many, one) ** 2
        for made in deed.makes:
            for one in deed.reads - deed.makes:
                needs[made, one] += deed.worth * tells(many, made)
    return links, needs, demand


def _alike(data: Collection[str]) -> where_parts.Links:
    """Those with a rare word of their name in common mostly belong together too: `issue_comments` and `issue_links`."""
    words = {one: {word.removesuffix("s") for word in re.split(r"[^a-z0-9]+", where_map.apart(one).lower()) if len(word) > 2} for one in data}  # fmt: skip
    having: dict[str, list[str]] = defaultdict(list)
    for one in sorted(data):
        for word in words[one]:
            having[word].append(one)
    found: where_parts.Links = defaultdict(float)
    for some in having.values():
        if 1 < len(some) <= max(4, len(data) // 4):
            for one, other in combinations(some, 2):
                found[one, other] += 1 / len(some)
    return found


def _in_order(some: Collection[str], needs: Mapping[tuple[str, str], float], demand: Counter[str]) -> list[str]:  # fmt: skip
    """What has to be there first comes first: always the one that needs least of what is left. Of two that need as little it is the
    one that more others need."""

    def before(one: str, other: str) -> float:
        a, b = needs.get((one, other), 0.0), needs.get((other, one), 0.0)
        return (a - b) / (a + b + _SAYS)

    left, found = sorted(some), list[str]()
    while left:
        first = min(left, key=lambda one: (round(sum(before(one, other) for other in left), 1), -demand[one], one))  # fmt: skip
        found.append(first)
        left.remove(first)
    return found


def _weight(deed: Deed, demand: Counter[str]) -> float:
    """How much would be missing without it: what many need, and where many come in."""
    kind = {MAKES: 1.5, CHANGES: 1.0, READS: 0.5, REMOVES: 0.4}[deed.what]
    # Where a person or another program comes in counts more than what starts inside.
    kind *= 0.4 if all(step.kind == EVENT for step in deed.doors) else 1.0
    return math.sqrt(deed.worth) * kind * math.log(2 + demand[deed.data]) * (1 + math.log(1 + len(deed.doors) + deed.uses))  # fmt: skip


_PARAMETER: Final = re.compile(r"/(?:\{[^/]*\}|\[[^/]*\]|:[^/]+)")


def _needs_first(a: Deed, b: Deed) -> bool:
    """`/lists/{id}/rows` needs what `POST /lists` has made."""
    makes = {door.label.partition(" ")[2] for door in a.doors if door.label.startswith("POST ")}  # fmt: skip
    asks = {door.label.rpartition(" ")[2] for door in b.doors if door.kind in (PAGE, ROUTE)}  # fmt: skip
    return any(one[: hit.start()] in makes for one in asks for hit in _PARAMETER.finditer(one))  # fmt: skip


def _before(a: Deed, b: Deed, at: Mapping[str, int], calls: Collection[tuple[str, str]]) -> float:  # fmt: skip
    """How much says that `a` comes before `b`, and not the other way round."""
    # Whoever makes something comes before all that finds it there.
    says = 1.0 * len(a.makes & (b.reads | b.writes) - b.makes)
    says += (
        1.0 if a.data in b.reads and a.data not in b.makes and a.what == MAKES else 0.0
    )
    says += 1.5 * any((one.key, other.key) in calls for one in a.doors for other in b.doors)  # fmt: skip
    says += 1.5 * _needs_first(a, b)
    if a.data != b.data and at.get(a.data, 0) < at.get(b.data, 0):
        says += 0.6
    if a.data == b.data and _WHEN[a.what] < _WHEN[b.what]:
        says += 0.8
    # To look at something and to clear it away comes last.
    if _WHEN[a.what] < 2 <= _WHEN[b.what]:
        says += 2.0
    return says


_WHEN: Final = {MAKES: 0, CHANGES: 1, READS: 2, REMOVES: 3}


def _proved(a: Deed, b: Deed, calls: Collection[tuple[str, str]]) -> bool:
    """The code itself says that `a` comes before `b`: it calls it, or makes what the address of `b` asks for."""
    return _needs_first(a, b) or any((one.key, other.key) in calls for one in a.doors for other in b.doors)  # fmt: skip


def in_order(some: Sequence[Deed], at: Mapping[str, int], calls: Collection[tuple[str, str]], told: bool = False) -> list[Deed]:  # fmt: skip
    """The order against which the least speaks. There are so few that all of them can be weighed. If somebody has told them in this order
    already, only what the code proves counts against it."""
    many = len(some)

    def much(n: int, m: int) -> float:
        if n == m:
            return 0.0
        return (n < m) + 1.6 * many * _proved(some[n], some[m], calls) if told else _before(some[n], some[m], at, calls)  # fmt: skip

    says = [[much(n, m) for m in range(many)] for n in range(many)]
    best: dict[int, tuple[float, tuple[int, ...]]] = {0: (0.0, ())}
    for done in range(1, 1 << many):
        rows: list[tuple[float, tuple[int, ...]]] = []
        for last in range(many):
            if done >> last & 1:
                before, order = best[done & ~(1 << last)]
                rows.append((before + sum(says[one][last] for one in order), (*order, last)))  # fmt: skip
        best[done] = max(rows, key=lambda row: (round(row[0], 6), [-n for n in row[1]]))
    return [some[n] for n in best[(1 << many) - 1][1]]


def _story(some: Collection[str], mine: Sequence[Deed], needs: Mapping[tuple[str, str], float], demand: Counter[str], calls: Collection[tuple[str, str]]) -> Way:  # fmt: skip
    """The steps that tell what happens to this data, from where it comes in to where it goes out."""
    order = _in_order(some, needs, demand)
    at = {one: n for n, one in enumerate(order)}
    left = sorted(mine, key=lambda deed: deed.doors[0].key)
    much = {id(deed): _weight(deed, demand) for deed in mine}
    chosen: list[Deed] = []
    of, both = Counter[str](), Counter[tuple[str, str]]()
    looks = 0

    def worth(deed: Deed) -> float:
        """What says the same as another one that is there already is worth less."""
        return much[id(deed)] * 0.6 ** of[deed.data] * 0.5 ** both[deed.what, deed.data]

    while left and len(chosen) < MOST:
        best = max(left, key=worth)
        left.remove(best)
        if best.what == READS and looks == _LOOKS or best.what == REMOVES and len(mine) > MOST:  # fmt: skip
            continue
        looks += best.what == READS
        of[best.data] += 1
        both[best.what, best.data] += 1
        chosen.append(best)
    more = sorted((deed for deed in mine if deed not in chosen), key=lambda deed: (-worth(deed), deed.doors[0].key))  # fmt: skip
    return Way(order, in_order(chosen, at, calls), list(mine), sum(much.values()), [*chosen, *more][:MAYBE], at)  # fmt: skip


def _also(ways: Sequence[Way], all_: Sequence[Deed], demand: Counter[str]) -> list[Way]:
    """What belongs to another way and needs what this one is about: a page is published on one, and opened on another."""
    found: list[Way] = []
    for way in ways:
        made = {deed.data for deed in way.deeds if deed.what == MAKES}
        if not made:
            found.append(way)
            continue
        main = max(sorted(made), key=lambda one: demand[one])
        mine = {id(deed) for deed in way.all_}
        others = [deed for deed in all_ if id(deed) not in mine and main in deed.reads]
        others.sort(key=lambda deed: (-_weight(deed, demand), deed.doors[0].key))
        found.append(way._replace(maybe=[*way.maybe, *others[:ALSO]]))
    return found


def ways(steps: Sequence[Step], links: Sequence[Link]) -> list[Way]:
    """What people do with this program, the ways that most of it is there for first."""
    all_ = deeds(steps, links)
    pairs, needs, demand = _hang(all_)
    # Only what is handed on holds steps together: one writes it, and one reads it.
    handed = {one for deed in all_ for one in deed.writes} & {one for deed in all_ for one in deed.reads}  # fmt: skip
    pairs = {pair: w for pair, w in pairs.items() if w > 0 and handed.issuperset(pair)}
    near = where_parts.around(pairs, handed)
    for (one, other), w in _alike(handed).items():
        near[one][other] = near[other][one] = near[one].get(other, 0.0) + _ALIKE * w
    calls = {(link.a, link.b) for link in links if link.by != INSIDE}
    found: list[Way] = []
    for fine in _FINE:
        found = []
        for some in where_parts.groups(near, fine):
            mine = [deed for deed in all_ if deed.data in some]
            if len(mine) >= FEWEST and any(deed.what == MAKES for deed in mine):
                found.append(_story(some, mine, needs, demand, calls))
        most = max((len(way.all_) for way in found), default=0)
        if most <= max(3 * MOST, _SHARE * len(all_)):
            break
    found = [way for way in found if len(way.deeds) >= FEWEST]
    found.sort(key=lambda way: (-way.worth, way.data[0]))
    return _also(found[:MANY], all_, demand)
