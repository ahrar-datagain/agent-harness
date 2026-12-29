"""The ways of a program, found in its code (`where_ways`) and kept: with names, once for each commit across machines.

A small model names them in one call, and is asked again only for what has changed. It gets the labels that stand in the code and the
names of the data, never code. Without it, those labels are the names. Everybody else reads what is kept, in milliseconds."""

import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    ask,
    files,
    screen,
    where,
    where_map,
    where_picture,
    where_says,
    where_shared,
    where_steps,
    where_ways,
)
from harness_core.errors import HarnessError
from harness_core.where_facts import MAKES, READS
from harness_core.where_steps import PAGE, ROUTE, Link, Step
from harness_core.where_ways import WRITES, Deed, Way

type Row = dict[str, Any]

FORM: Final = 3
"""It goes up when the same commit gives other ways."""
_NAMED: Final = frozenset((1, 2, FORM))
"""From a row in one of these forms the names are taken over, so that nobody is asked for them again."""
WAIT_S: Final = 120.0
EACH: Final = 3
"""In so many ways a place can lie at most. What lies in more is there for all of them and says nothing."""
DATA: Final = 6
"""So many tables or files of a step are named, those that say most about it first."""
SCREENS: Final = 3
BESIDE: Final = 12
"""So much of what lies on no way is named."""
WAY, STEP = 45, 34
"""So many letters a name has at most. A picture has no room for more."""
_READ: Final = 0.3
"""If the screens are known to ask for more of the addresses than this share, the others are asked by nobody there."""
_SAME: Final = 1 / 3
"""Ask again about a group without a story when more than this share of its doors has changed."""
_SYSTEM: Final = """You tell the person who owns a program what happens in it. They don't read code. A program has found doors, where somebody or something comes in, and grouped them by the data they share. For each door you get its label from the code, the tables or files it reads, makes, changes or removes, and the screens that ask for it.
For each group find the one story in it that somebody really goes through from beginning to end, such as: publish a page, share it, somebody opens it, comments, a new version, it goes live. Choose its three to eight doors and put them in the order in which they happen: before each door ask what has to be done already so that it can work, and take that in if it is there (a page is published before a visitor fills it in). "No screen asks for it" means that nobody gets there by hand: take such a door only if visitors, another program or a clock use it, and never a story of nothing but such doors. Doors that one screen asks for mostly belong together. Leave out settings, lists, clean-up, repairs of what went wrong, and doors that only do the same again in another place. To make, change, look at and remove one kind of thing is no story either (a filter, a key, a template). If a group has none, answer "none" for it: five true ways are better than ten that hold everything. Two groups never tell the same story.
Give each story a name of two to six plain words, at most 45 letters, that says from where to where it goes or what is achieved, for the people who use the program (no table names, no technical words), and one sentence of at most twenty words that says what happens. Give each chosen door a name of two to five plain words, at most 30 letters, that begins with a verb. Say nothing that the labels don't show. What had a name before keeps it as long as it fits: people know it.
Answer with JSON only: {"ways": [{"group": 0, "name": "...", "says": "...", "doors": [{"door": 4, "name": "..."}, {"door": 1, "name": "..."}]}, {"group": 1, "none": true}]}"""


def _store(root: Path) -> Path:
    return where_picture.kept_at(root, ".common.ways.json")


def _slug(said: str, most: int = 60) -> str:
    return re.sub(r"[^a-z0-9]+", "-", where_map.apart(said).lower()).strip("-")[:most].strip("-") or "way"  # fmt: skip


def _plain(step: Step, deed: Deed) -> str:
    """A name out of what the code says, as long as no model has given one."""
    words = where_map.apart(step.label.partition(" ")[2] if step.kind == "route" else step.label)  # fmt: skip
    words = re.sub(r"[{\[:<][^/}\]]*[}\]>]?|\b(?:api|v\d+)\b|[/*]", " ", words)
    said = " ".join(words.split()) or step.name
    does = {"reads": "Look at", "makes": "Add", "changes": "Change", "removes": "Remove"}[deed.what]  # fmt: skip
    return f"{does} {said}"[:STEP] if step.kind == "route" else said[:STEP]


def _data(deed: Deed, what: Iterable[str]) -> list[str]:
    found: dict[str, float] = {}
    for step in deed.doors:
        for one in what:
            for name, w in step.does[one].items():
                found[name] = max(found.get(name, 0.0), w)
    return [name for name, _ in sorted(found.items(), key=lambda row: (row[0] != deed.data, -row[1], row[0]))][:DATA]  # fmt: skip


def _links(ways: Sequence[Way], ids: Mapping[str, str], links: Sequence[Link]) -> list[Row]:  # fmt: skip
    """Who hands on to whom, as few as say it: each step from the nearest one before it that writes what it reads, and between two ways
    from the step that makes what is needed there most. A call from one step to another one is a link as well."""
    found: dict[tuple[str, str], str] = {}
    makers: dict[str, tuple[int, str]] = {}
    for n, way in enumerate(ways):
        for deed in way.deeds:
            if deed.what == MAKES:
                makers.setdefault(deed.data, (n, deed.doors[0].key))
    for n, way in enumerate(ways):
        for m, deed in enumerate(way.deeds):
            me, before = deed.doors[0].key, way.deeds[:m][::-1]
            needs = [one for one in dict.fromkeys((deed.data, *_data(deed, (READS,)))) if one == deed.data or one in deed.reads]  # fmt: skip
            near = [(other.doors[0].key, one) for one in needs for other in before if one in other.writes][:1]  # fmt: skip
            far = [(makers[one][1], one) for one in needs[:3] if one in makers and makers[one][0] != n][:1]  # fmt: skip
            for a, one in (*near, *far):
                found.setdefault((a, me), one)
    for link in links:
        if link.a in ids and link.b in ids:
            found.setdefault((link.a, link.b), "call")
    return [{"from": ids[a], "to": ids[b], "by": by} for (a, b), by in found.items() if a != b]  # fmt: skip


class Told(NamedTuple):
    """What a way is, once somebody has told it: its doors in order, and the names."""

    name: str
    says: str
    keys: list[str]
    names: dict[str, str]
    pool: list[str]
    """The doors it was chosen from."""


def _again(ways: Sequence[Way], old: Sequence[Row]) -> list[Row | None]:
    """A group can borrow doors from its neighbours. Match all groups together so the closest one gets the story.
    A group without a story must still have much the same doors."""
    pools = [{deed.doors[0].key for deed in way.maybe} for way in ways]
    pairs: list[tuple[bool, int, int, int]] = []
    for i, row in enumerate(old):
        before = set(row["pool"])
        for n, pool in enumerate(pools):
            if row["keys"]:
                if not pool.issuperset(row["keys"]):
                    continue
            elif len(pool ^ before) > _SAME * len(pool | before):
                continue
            pairs.append((not row["keys"], -len(pool & before), n, i))

    kept: list[Row | None] = [None] * len(ways)
    used: set[int] = set()
    for _, _, n, i in sorted(pairs):
        if kept[n] is None and i not in used:
            kept[n] = old[i]
            used.add(i)
    return kept


def _line(n: int, deed: Deed, was: str, asked: Mapping[str, Sequence[str]]) -> str:
    door = deed.doors[0]
    screens = list(dict.fromkeys(one for door in deed.doors for one in asked.get(door.key, ())))  # fmt: skip
    does = "; ".join(f"{what} {', '.join(some[:4])}" for what, some in (("reads", _data(deed, (READS,))), (f"{deed.what} {deed.data}, writes", _data(deed, WRITES))) if some and (what == "reads" or deed.what != READS))  # fmt: skip
    more = (
        f" · from {', '.join(screen.line(one, 40) for one in screens[:SCREENS])}"
        if screens
        else ""
    )
    if not screens and door.key in asked:
        more = " · no screen asks for it"
    more += f' · "{screen.line(door.says, 100)}"' if door.says else ""
    return f"{n}. {door.kind} {screen.line(door.label, 90)} · {does}{more}" + (f" · called {was!r}" if was else "")  # fmt: skip


def _asked(all_: Sequence[Step], links: Sequence[Link]) -> dict[str, list[str]]:
    """The screens that ask for each door. None at all: nobody there asks for this address, as far as the others can be read."""
    pages = {step.key: step.label for step in all_ if step.kind == PAGE}
    found: dict[str, list[str]] = defaultdict(list)
    for link in links:
        if link.a in pages and link.b not in pages:
            found[link.b].append(pages[link.a])
    routes = [step.key for step in all_ if step.kind == ROUTE]
    if sum(key in found for key in routes) > _READ * len(routes):
        found |= {key: [] for key in routes if key not in found}
    return found


def _tell(project: str, ways: Sequence[tuple[int, Way]], names: Mapping[str, str], taken: Sequence[str], asked: Mapping[str, Sequence[str]]) -> tuple[dict[int, Told | None], Row]:  # fmt: skip
    """Ask once for all ways that nobody has told yet. None: there is no story in it."""
    said = [f"The program is called {screen.line(project, 80)}."]
    said += [f"Told already: {', '.join(taken)}."] if taken else []
    for n, (_, way) in enumerate(ways):
        lines = [_line(m, deed, names.get(deed.doors[0].key, ""), asked) for m, deed in enumerate(way.maybe)]  # fmt: skip
        said.append("\n".join([f"Group {n}:", *lines]))
    reply = where_says.question(_SYSTEM, "\n\n".join(said), limit_s=100)
    why, found = reply.why, dict[int, Told | None]()
    try:
        for row in (reply.answer or {}).get("ways", []):
            at, way = ways[int(row["group"])]
            if row.get("none"):
                found[at] = None
                continue
            name, sentence = (
                screen.line(row["name"], WAY),
                screen.line(row["says"], 220),
            )
            doors = {way.maybe[int(one["door"])].doors[0].key: screen.line(one["name"], STEP) for one in row["doors"]}  # fmt: skip
            if name and sentence and where_ways.FEWEST <= len(doors) <= where_ways.MOST:
                pool = [deed.doors[0].key for deed in way.maybe]
                found[at] = Told(name, sentence, list(doors), doors, pool)
    except AttributeError, IndexError, KeyError, TypeError, ValueError:
        why = ask.BROKEN
    return found, {"why_not": why, "tokens_in": reply.tokens_in, "tokens_out": reply.tokens_out, "seconds": reply.seconds}  # fmt: skip


def _lies(ways: Sequence[Way], ids: Sequence[str]) -> dict[str, list[tuple[str, int]]]:  # fmt: skip
    """On which way and at which of its steps each place lies, the one that it says most about first. A step that isn't told
    lies where its data does."""
    found: dict[str, dict[str, tuple[float, int]]] = defaultdict(dict)
    for way, name in zip(ways, ids, strict=True):
        at: dict[tuple[str, str], int] = {}
        for n, deed in enumerate(way.deeds, 1):
            at.setdefault((deed.what, deed.data), n)
        by = {data: n for (_, data), n in reversed(at.items())}
        chosen = {id(deed): n for n, deed in enumerate(way.deeds, 1)}
        mine = {id(deed) for deed in way.all_}
        for deed in (*way.all_, *(deed for deed in way.deeds if id(deed) not in mine)):
            n = chosen.get(id(deed)) or at.get((deed.what, deed.data)) or by.get(deed.data)  # fmt: skip
            if not n:
                continue
            for step in deed.doors:
                for place, much in step.reached.items():
                    if much > where_steps.LEAST and much * (id(deed) in chosen or 0.8) > found[place].get(name, (0.0, 0))[0]:  # fmt: skip
                        found[place][name] = much * (id(deed) in chosen or 0.8), n
    lies: dict[str, list[tuple[str, int]]] = {}
    for place, some in found.items():
        best = sorted(some.items(), key=lambda row: (-row[1][0], row[0]))
        near = [(name, n) for name, (much, n) in best if much > 0.6 * best[0][1][0]]
        if len(near) <= EACH:
            lies[place] = near
    return lies


def _beside(all_: Sequence[Step], ways: Sequence[Way]) -> list[tuple[str, int]]:
    """What people can do here that lies on none of the ways, such as settings: what it's about, and how many doors lead there.
    What a step changes says more about it than what it reads."""
    on = {door.key for way in ways for deed in (*way.all_, *way.deeds) for door in deed.doors}  # fmt: skip
    about: Counter[str] = Counter()
    for step in all_:
        if step.key not in on:
            some = [(w * (0.5 if what == READS else 1.0), one) for what in (*WRITES, READS) for one, w in step.does[what].items()]  # fmt: skip
            about[max(some)[1] if some else ""] += 1
    return sorted(about.items(), key=lambda row: (not row[0], -row[1], row[0]))


def _make(project: str, kept: Row, maps: Sequence[tuple[str, where.Map]], of: Mapping[str, int], made: float, *, busy: bool = False) -> Row:  # fmt: skip
    several = len(maps) > 1
    all_, links = where_steps.steps([where_steps.Repo(one.db, one.repo, one.commit, one.sentences, prefix if several else "") for prefix, one in maps])  # fmt: skip
    found = where_ways.ways(all_, links)
    old: list[Row] = [*kept.get("ways", []), *kept.get("none", [])]
    old = [row.copy() for row in old if row["told"]]
    names: dict[str, str] = {row["key"]: row["name"] for row in kept.get("steps", []) if row["told"]}  # fmt: skip
    by_place = {f"{step.path}:{step.name}": step.key for step in all_}
    split = {row["key"]: key for row in kept.get("steps", []) if (key := by_place.get(row["at"], "")).startswith(row["key"] + " @ ")}  # fmt: skip
    if split:
        names = {split.get(key, key): name for key, name in names.items()}
        for row in old:
            for field in ("keys", "pool"):
                row[field] = [split.get(key, key) for key in row[field]]
    told: dict[int, Told | None] = {}
    ids: dict[int, str] = {}
    for n, near in enumerate(_again(found, old)):
        if near:
            ids[n] = near["id"]
            told[n] = Told(near["name"], near["says"], near["keys"], names, near["pool"]) if near["keys"] else None  # fmt: skip
    new = [(n, way) for n, way in enumerate(found) if n not in told and all(deed.doors[0].says for deed in way.maybe)]  # fmt: skip
    left = len(found) - len(told) - len(new)
    named: Row = {}
    if new and not busy:
        more, named = _tell(project, new, names, [one.name for one in told.values() if one], _asked(all_, links))  # fmt: skip
        told |= more
    if left:
        named.update(waiting=left, why_not=named.get("why_not") or where_says.WAITING)
    calls = {(link.a, link.b) for link in links if link.by != where_steps.INSIDE}
    ways: list[tuple[Way, Row]] = []
    none: list[Row] = []
    steps: dict[str, Row] = {}
    by_key: dict[str, str] = {}
    taken = {*ids.values()}
    for n, way in enumerate(found):
        pool = [deed.doors[0].key for deed in way.maybe]
        its = told.get(n)
        if n in told and its is None:
            none.append({"id": "", "name": "", "says": "", "keys": [], "pool": pool, "told": True})  # fmt: skip
            continue
        if its:
            deed_of = {deed.doors[0].key: deed for deed in way.maybe}
            way = way._replace(deeds=where_ways.in_order([deed_of[key] for key in its.keys], way.at, calls, told=True))  # fmt: skip
        name = its.name if its else screen.line(where_map.apart(way.data[0]).capitalize(), WAY)  # fmt: skip
        slug = ids.get(n) or _free(_slug(name, 40), taken)
        taken.add(slug)
        for deed in way.deeds:
            door = deed.doors[0]
            if door.key not in by_key:
                by_key[door.key] = _free(_slug(door.key), steps)
            said = (its.names if its else {}).get(door.key) or names.get(door.key, "")
            steps.setdefault(
                by_key[door.key],
                {
                    **{"id": by_key[door.key], "name": said or _plain(door, deed), "kind": door.kind, "at": f"{door.path}:{door.name}", "part": of.get(door.path)},
                    **{"reads": _data(deed, (READS,)), "changes": _data(deed, WRITES), "outside": list(door.outside), "uses": deed.uses},
                    **{"key": door.key, "label": door.label, "told": bool(said)},
                },
            )  # fmt: skip
        keys = [deed.doors[0].key for deed in way.deeds]
        ways.append((way, {"id": slug, "name": name, "says": its.says if its else "", "steps": [by_key[key] for key in keys], "keys": keys, "pool": pool, "told": bool(its)}))  # fmt: skip
    shown = [way for way, _ in ways]
    return {
        **{"form": FORM, "map": where_map.FORM, "project": project, "commits": {prefix: one.commit for prefix, one in maps}},
        **{"made": int(made), "ways": [row for _, row in ways], "none": none, "steps": list(steps.values())},
        **{"links": _links(shown, by_key, links), "named": named, "all": len(all_), "beside": _beside(all_, shown)},
        "lies": _lies(shown, [row["id"] for _, row in ways]),
    }  # fmt: skip


def _free(name: str, taken: Collection[str]) -> str:
    while name in taken:
        name += "-2"
    return name


def _kept(at: Path) -> Row:
    said = files.read_state(at)
    return said if isinstance(said, dict) and said.get("form") in _NAMED and said.get("map") == where_map.FORM else {}  # fmt: skip


def _is_of(kept: Row, commits: Mapping[str, str]) -> bool:
    return kept.get("form") == FORM and kept.get("commits") == commits


def keep(root: Path, wait_s: float = WAIT_S, *, pinned: tuple[where_shared.Program, Row] | None = None) -> Row:  # fmt: skip
    """The ways as they are for the main line now. Whoever comes first makes them, once, and all others read those. They may
    have been made offline with a different numbering of the parts. Questions about a file use the names in this checkout, even
    if another machine named the repositories differently."""
    if pinned is None:
        here = where_shared.program(root)
        parts = where_picture.picture(root, here, wait_s)
    else:
        here, parts = pinned
    prefixes = parts["prefixes"]
    of = {file: part["id"] for part in parts["parts"] for file in part["files"]}

    def make(before: Row, busy: bool) -> Row:
        with where.of_the_line(root, wait_s, pinned=here.ordered(prefixes)) as maps:
            return _make(
                parts["project"],
                before,
                list(zip(prefixes.values(), maps, strict=True)),
                of,
                time.time(),
                busy=busy,
            )

    old = where_picture.kept_at(root, ".ways.json")
    kept = where_shared.keep(
        here._replace(prefixes=prefixes),
        "ways",
        old,
        make,
        wait_s,
        parts=parts,
        read_old=_kept,
    )
    if not _is_of(kept, parts["commits"]):
        raise where.NoAnswer("where_not_made", why="the ways belong to another picture")
    for step in kept["steps"]:
        step["part"] = of.get(step["at"].rpartition(":")[0])
    kept["project"] = parts["project"]
    several = len(where.repositories(root)) > 1
    kept["local"] = {
        f"{repo.name}/" if several else "": prefixes[first]
        for first, (repo, _, _) in here.repos.items()
    }
    at = _store(root)
    if _kept(at) != kept:
        files.atomic_write(at, json.dumps(kept, ensure_ascii=False).encode())
    return kept


_SHOWN: Final = ("id", "name", "kind", "at", "part", "reads", "changes", "outside", "uses")  # fmt: skip


def data(root: Path) -> Row:
    """In the form that the page of Colophon reads."""
    kept = keep(root)
    return {
        **({"busy": True} if kept.get("busy") else {}),
        **{"format": 1, "commit": "+".join(commit[:9] for commit in kept["commits"].values()), "made": kept["made"], "named": kept["named"]},
        "ways": [{key: way[key] for key in ("id", "name", "says", "steps")} for way in kept["ways"]],
        **{"steps": [{key: step[key] for key in _SHOWN} for step in kept["steps"]], "links": kept["links"]},
    }  # fmt: skip


def told(root: Path) -> str:
    """The ways for whoever reads them at a shell."""
    kept = keep(root)
    steps = {step["id"]: step for step in kept["steps"]}
    commit = "+".join(commit[:9] for commit in kept["commits"].values())
    if not kept["ways"]:
        return f"No way is found in {screen.name(kept['project'])} at {commit}: too few of its steps hand on data that the code names."  # fmt: skip
    said = [f"{screen.name(kept['project'])} at {commit}: {len(kept['ways'])} way{'s' * (len(kept['ways']) > 1)}, from {kept['all']:,} places where somebody or something comes in"]  # fmt: skip
    for way in kept["ways"]:
        said.append(f"\n{way['name']}" + (f"\n  {way['says']}" if way["says"] else ""))
        for n, one in enumerate(way["steps"], 1):
            step = steps[one]
            part = f" · part {step['part']}" if step["part"] is not None else ""
            said.append(f"  {n}. {step['name']}  ({screen.line(step['label'], 80)})\n     {screen.name(step['at'])}{part}")  # fmt: skip
            does = [f"{what} {', '.join(map(screen.name, step[key]))}" for what, key in (("reads", "reads"), ("changes", "changes"), ("calls", "outside")) if step[key]]  # fmt: skip
            said += [f"     {' · '.join(does)}"] if does else []
    said.append("")
    if some := kept["beside"]:
        about = [f"{screen.line(where_map.apart(name), 40)} ({n})" for name, n in some[:BESIDE] if name]  # fmt: skip
        rest = sum(n for _, n in some[BESIDE:]) + sum(n for name, n in some[:BESIDE] if not name)  # fmt: skip
        said.append(f"Beside it, on none of these ways: {', '.join([*about, *([f'{rest} more'] if rest else [])])}.")  # fmt: skip
    if why := kept["named"].get("why_not"):
        said.append(f"The new names come from the code for now ({why}). The model will be asked again.")  # fmt: skip
    return "\n".join(said)


def _read(root: Path) -> Row:
    """What is kept, also if it's of the commit before. Nothing is made, and nobody waits."""
    try:
        return _kept(_store(root))
    except HarnessError, OSError, ValueError:
        return {}


def ways(root: Path) -> list[Row]:
    """The ways with their steps, for whoever may not wait. Empty if there are none yet."""
    return whole(_read(root))


def whole(kept: Mapping[str, Any]) -> list[Row]:
    """The ways of a row (`keep`), each with all of its steps."""
    steps = {step["id"]: {key: step[key] for key in ("name", "at", "kind", "label")} for step in kept.get("steps", [])}  # fmt: skip
    return [{**{key: way[key] for key in ("id", "name", "says")}, "steps": [steps[one] for one in way["steps"]]} for way in kept.get("ways", [])]  # fmt: skip


def ways_at(root: Path, places: Sequence[str]) -> dict[str, list[Row]]:
    """For each of these places, as `file:name`, on which ways it lies: the step, how many the way has, and the steps around it."""
    kept = _read(root)
    if not kept:
        return {}
    steps = {step["id"]: step["name"] for step in kept["steps"]}
    of = {way["id"]: way for way in kept["ways"]}
    found: dict[str, list[Row]] = {}
    for place in dict.fromkeys(places):
        alias = next(
            (
                there + place[len(here) :]
                for here, there in kept.get("local", {}).items()
                if place.startswith(here)
            ),
            place,
        )
        for name, n in kept["lies"].get(alias, ()):
            its = [steps[one] for one in of[name]["steps"]]
            around = {"before": its[n - 2] if n > 1 else "", "after": its[n] if n < len(its) else ""}  # fmt: skip
            found.setdefault(place, []).append({"way": of[name]["name"], "step": n, "of": len(its), "name": its[n - 1], **around})  # fmt: skip
    return found


class On(NamedTuple):
    """A way on which some places lie."""

    said: str
    """In a line: which of its steps they are, and what comes before and after."""
    places: list[int]
    """Which of them, as they were named, from 0."""


def lie_on(root: Path, places: Sequence[str], ranked: bool = False) -> list[On]:
    """The ways on which these places (`file:name`) lie, at most `EACH`: that with the most of them first, or if they are `ranked` that with
    the first ones. Empty if nobody has found the ways yet. It takes some milliseconds, and never fails."""
    at = ways_at(root, places)
    much: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    those: dict[str, list[int]] = defaultdict(list)
    rows: dict[tuple[str, int], Row] = {}
    for n, place in enumerate(places):
        for row in at.get(place, ()):
            way, step = row["way"], row["step"]
            much[way][step] += 1 / (1 + n) if ranked else 1.0
            those[way].append(n)
            rows[way, step] = row
    best = sorted(much, key=lambda way: (-sum(much[way].values()), way))[:EACH]
    found: list[On] = []
    for way in best:
        steps = sorted(much[way])
        first = rows[way, max(steps, key=lambda step: (much[way][step], -step))]
        said = on(first)
        if len(steps) > 1:
            others = [f"{step} ({rows[way, step]['name']})" for step in steps if step != first["step"]]  # fmt: skip
            said += f"; also step{'s' if len(others) > 1 else ''} {', '.join(others)}"
        found.append(On(said, those[way]))
    return found


def on(row: Mapping[str, Any]) -> str:
    """One of them in a line."""
    said = f"step {row['step']} of {row['of']} of {row['way']!r}: {row['name']}"
    around = [f"{how} it {row[key]!r}" for how, key in (("before", "before"), ("after", "after")) if row[key]]  # fmt: skip
    return "; ".join([said, *around])
