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
_NAMED: Final = frozenset((1, 2, FORM))
WAIT_S: Final = 120.0
EACH: Final = 3
DATA: Final = 6
SCREENS: Final = 3
BESIDE: Final = 12
WAY, STEP = 45, 34
_READ: Final = 0.3
_SAME: Final = 1 / 3
_SYSTEM: Final = """You tell the person who owns a program what happens in it. They don't read code. A program has found doors, where somebody or something comes in, and grouped them by the data they share. For each door you get its label from the code, the tables or files it reads, makes, changes or removes, and the screens that ask for it.
For each group find the one story in it that somebody really goes through from beginning to end, such as: publish a page, share it, somebody opens it, comments, a new version, it goes live. Choose its three to eight doors and put them in the order in which they happen: before each door ask what has to be done already so that it can work, and take that in if it is there (a page is published before a visitor fills it in). "No screen asks for it" means that nobody gets there by hand: take such a door only if visitors, another program or a clock use it, and never a story of nothing but such doors. Doors that one screen asks for mostly belong together. Leave out settings, lists, clean-up, repairs of what went wrong, and doors that only do the same again in another place. To make, change, look at and remove one kind of thing is no story either (a filter, a key, a template). If a group has none, answer "none" for it: five true ways are better than ten that hold everything. Two groups never tell the same story.
Give each story a name of two to six plain words, at most 45 letters, that says from where to where it goes or what is achieved, for the people who use the program (no table names, no technical words), and one sentence of at most twenty words that says what happens. Give each chosen door a name of two to five plain words, at most 30 letters, that begins with a verb. Say nothing that the labels don't show. What had a name before keeps it as long as it fits: people know it.
Answer with JSON only: {"ways": [{"group": 0, "name": "...", "says": "...", "doors": [{"door": 4, "name": "..."}, {"door": 1, "name": "..."}]}, {"group": 1, "none": true}]}"""


def _store(root: Path) -> Path:
    return where_picture.kept_at(root, ".common.ways.json")


def _slug(said: str, most: int = 60) -> str:
    return re.sub(r"[^a-z0-9]+", "-", where_map.apart(said).lower()).strip("-")[:most].strip("-") or "way"


def _plain(step: Step, deed: Deed) -> str:
    words = where_map.apart(step.label.partition(" ")[2] if step.kind == "route" else step.label)
    words = re.sub(r"[{\[:<][^/}\]]*[}\]>]?|\b(?:api|v\d+)\b|[/*]", " ", words)
    said = " ".join(words.split()) or step.name
    does = {"reads": "Look at", "makes": "Add", "changes": "Change", "removes": "Remove"}[deed.what]
    return f"{does} {said}"[:STEP] if step.kind == "route" else said[:STEP]


def _data(deed: Deed, what: Iterable[str]) -> list[str]:
    found: dict[str, float] = {}
    for step in deed.doors:
        for one in what:
            for name, w in step.does[one].items():
                found[name] = max(found.get(name, 0.0), w)
    return [name for name, _ in sorted(found.items(), key=lambda row: (row[0] != deed.data, -row[1], row[0]))][:DATA]


def _links(ways: Sequence[Way], ids: Mapping[str, str], links: Sequence[Link]) -> list[Row]:
    found: dict[tuple[str, str], str] = {}
    makers: dict[str, tuple[int, str]] = {}
    for n, way in enumerate(ways):
        for deed in way.deeds:
            if deed.what == MAKES:
                makers.setdefault(deed.data, (n, deed.doors[0].key))
    for n, way in enumerate(ways):
        for m, deed in enumerate(way.deeds):
            me, before = deed.doors[0].key, way.deeds[:m][::-1]
            needs = [one for one in dict.fromkeys((deed.data, *_data(deed, (READS,)))) if one == deed.data or one in deed.reads]
            near = [(other.doors[0].key, one) for one in needs for other in before if one in other.writes][:1]
            far = [(makers[one][1], one) for one in needs[:3] if one in makers and makers[one][0] != n][:1]
            for a, one in (*near, *far):
                found.setdefault((a, me), one)
    for link in links:
        if link.a in ids and link.b in ids:
            found.setdefault((link.a, link.b), "call")
    return [{"from": ids[a], "to": ids[b], "by": by} for (a, b), by in found.items() if a != b]


class Told(NamedTuple):
    name: str
    says: str
    keys: list[str]
    names: dict[str, str]
    pool: list[str]


def _again(ways: Sequence[Way], old: Sequence[Row]) -> list[Row | None]:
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
    screens = list(dict.fromkeys(one for door in deed.doors for one in asked.get(door.key, ())))
    does = "; ".join(
        f"{what} {', '.join(some[:4])}"
        for what, some in (("reads", _data(deed, (READS,))), (f"{deed.what} {deed.data}, writes", _data(deed, WRITES)))
        if some and (what == "reads" or deed.what != READS)
    )
    more = f" · from {', '.join(screen.line(one, 40) for one in screens[:SCREENS])}" if screens else ""
    if not screens and door.key in asked:
        more = " · no screen asks for it"
    more += f' · "{screen.line(door.says, 100)}"' if door.says else ""
    return f"{n}. {door.kind} {screen.line(door.label, 90)} · {does}{more}" + (f" · called {was!r}" if was else "")


def _asked(all_: Sequence[Step], links: Sequence[Link]) -> dict[str, list[str]]:
    pages = {step.key: step.label for step in all_ if step.kind == PAGE}
    found: dict[str, list[str]] = defaultdict(list)
    for link in links:
        if link.a in pages and link.b not in pages:
            found[link.b].append(pages[link.a])
    routes = [step.key for step in all_ if step.kind == ROUTE]
    if sum(key in found for key in routes) > _READ * len(routes):
        found |= {key: [] for key in routes if key not in found}
    return found


def _tell(
    project: str, ways: Sequence[tuple[int, Way]], names: Mapping[str, str], taken: Sequence[str], asked: Mapping[str, Sequence[str]]
) -> tuple[dict[int, Told | None], Row]:
    said = [f"The program is called {screen.line(project, 80)}."]
    said += [f"Told already: {', '.join(taken)}."] if taken else []
    for n, (_, way) in enumerate(ways):
        lines = [_line(m, deed, names.get(deed.doors[0].key, ""), asked) for m, deed in enumerate(way.maybe)]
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
            doors = {way.maybe[int(one["door"])].doors[0].key: screen.line(one["name"], STEP) for one in row["doors"]}
            if name and sentence and where_ways.FEWEST <= len(doors) <= where_ways.MOST:
                pool = [deed.doors[0].key for deed in way.maybe]
                found[at] = Told(name, sentence, list(doors), doors, pool)
    except AttributeError, IndexError, KeyError, TypeError, ValueError:
        why = ask.BROKEN
    return found, {"why_not": why, "tokens_in": reply.tokens_in, "tokens_out": reply.tokens_out, "seconds": reply.seconds}


def _lies(ways: Sequence[Way], ids: Sequence[str]) -> dict[str, list[tuple[str, int]]]:
    found: dict[str, dict[str, tuple[float, int]]] = defaultdict(dict)
    for way, name in zip(ways, ids, strict=True):
        at: dict[tuple[str, str], int] = {}
        for n, deed in enumerate(way.deeds, 1):
            at.setdefault((deed.what, deed.data), n)
        by = {data: n for (_, data), n in reversed(at.items())}
        chosen = {id(deed): n for n, deed in enumerate(way.deeds, 1)}
        mine = {id(deed) for deed in way.all_}
        for deed in (*way.all_, *(deed for deed in way.deeds if id(deed) not in mine)):
            n = chosen.get(id(deed)) or at.get((deed.what, deed.data)) or by.get(deed.data)
            if not n:
                continue
            for step in deed.doors:
                for place, much in step.reached.items():
                    if much > where_steps.LEAST and much * (id(deed) in chosen or 0.8) > found[place].get(name, (0.0, 0))[0]:
                        found[place][name] = much * (id(deed) in chosen or 0.8), n
    lies: dict[str, list[tuple[str, int]]] = {}
    for place, some in found.items():
        best = sorted(some.items(), key=lambda row: (-row[1][0], row[0]))
        near = [(name, n) for name, (much, n) in best if much > 0.6 * best[0][1][0]]
        if len(near) <= EACH:
            lies[place] = near
    return lies


def _beside(all_: Sequence[Step], ways: Sequence[Way]) -> list[tuple[str, int]]:
    on = {door.key for way in ways for deed in (*way.all_, *way.deeds) for door in deed.doors}
    about: Counter[str] = Counter()
    for step in all_:
        if step.key not in on:
            some = [(w * (0.5 if what == READS else 1.0), one) for what in (*WRITES, READS) for one, w in step.does[what].items()]
            about[max(some)[1] if some else ""] += 1
    return sorted(about.items(), key=lambda row: (not row[0], -row[1], row[0]))


def _make(project: str, kept: Row, maps: Sequence[tuple[str, where.Map]], of: Mapping[str, int], made: float, *, busy: bool = False) -> Row:
    several = len(maps) > 1
    all_, links = where_steps.steps([where_steps.Repo(one.db, one.repo, one.commit, one.sentences, prefix if several else "") for prefix, one in maps])
    found = where_ways.ways(all_, links)
    old: list[Row] = [*kept.get("ways", []), *kept.get("none", [])]
    old = [row.copy() for row in old if row["told"]]
    names: dict[str, str] = {row["key"]: row["name"] for row in kept.get("steps", []) if row["told"]}
    by_place = {f"{step.path}:{step.name}": step.key for step in all_}
    split = {row["key"]: key for row in kept.get("steps", []) if (key := by_place.get(row["at"], "")).startswith(row["key"] + " @ ")}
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
            told[n] = Told(near["name"], near["says"], near["keys"], names, near["pool"]) if near["keys"] else None
    new = [(n, way) for n, way in enumerate(found) if n not in told and all(deed.doors[0].says != "" for deed in way.maybe)]
    left = len(found) - len(told) - len(new)
    named: Row = {}
    if new and not busy:
        more, named = _tell(project, new, names, [one.name for one in told.values() if one], _asked(all_, links))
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
            none.append({"id": "", "name": "", "says": "", "keys": [], "pool": pool, "told": True})
            continue
        if its:
            deed_of = {deed.doors[0].key: deed for deed in way.maybe}
            way = way._replace(deeds=where_ways.in_order([deed_of[key] for key in its.keys], way.at, calls, told=True))
        name = its.name if its else screen.line(where_map.apart(way.data[0]).capitalize(), WAY)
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
                    **{
                        "id": by_key[door.key],
                        "name": said or _plain(door, deed),
                        "kind": door.kind,
                        "at": f"{door.path}:{door.name}",
                        "part": of.get(door.path),
                    },
                    **{"reads": _data(deed, (READS,)), "changes": _data(deed, WRITES), "outside": list(door.outside), "uses": deed.uses},
                    **{"key": door.key, "label": door.label, "told": bool(said)},
                },
            )
        keys = [deed.doors[0].key for deed in way.deeds]
        ways.append(
            (
                way,
                {
                    "id": slug,
                    "name": name,
                    "says": its.says if its else "",
                    "steps": [by_key[key] for key in keys],
                    "keys": keys,
                    "pool": pool,
                    "told": bool(its),
                },
            )
        )
    shown = [way for way, _ in ways]
    return {
        **{"form": FORM, "map": where_map.FORM, "project": project, "commits": {prefix: one.commit for prefix, one in maps}},
        **{"made": int(made), "ways": [row for _, row in ways], "none": none, "steps": list(steps.values())},
        **{"links": _links(shown, by_key, links), "named": named, "all": len(all_), "beside": _beside(all_, shown)},
        "lies": _lies(shown, [row["id"] for _, row in ways]),
    }


def _free(name: str, taken: Collection[str]) -> str:
    while name in taken:
        name += "-2"
    return name


def _kept(at: Path) -> Row:
    said = files.read_state(at)
    return said if isinstance(said, dict) and said.get("form") in _NAMED and said.get("map") == where_map.FORM else {}


def _is_of(kept: Row, commits: Mapping[str, str]) -> bool:
    return kept.get("form") == FORM and kept.get("commits") == commits


def keep(root: Path, wait_s: float = WAIT_S, *, pinned: tuple[where_shared.Program, Row] | None = None) -> Row:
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
    kept["local"] = {f"{repo.name}/" if several else "": prefixes[first] for first, (repo, _, _) in here.repos.items()}
    at = _store(root)
    if _kept(at) != kept:
        files.atomic_write(at, json.dumps(kept, ensure_ascii=False).encode())
    return kept


_SHOWN: Final = ("id", "name", "kind", "at", "part", "reads", "changes", "outside", "uses")


def data(root: Path, ticket: str | None = None) -> Row:
    kept = keep(root)
    result: Row = {
        **({"busy": True} if kept.get("busy") else {}),
        **{"format": 1, "commit": "+".join(commit[:9] for commit in kept["commits"].values()), "made": kept["made"], "named": kept["named"]},
        "ways": [{key: way[key] for key in ("id", "name", "says", "steps")} for way in kept["ways"]],
        **{"steps": [{key: step[key] for key in _SHOWN} for step in kept["steps"]], "links": kept["links"]},
    }
    if ticket:
        from harness_core import step_evidence

        links = step_evidence.lookup(root, kept, ticket)
        if not links:
            result["ticket_note"] = step_evidence.NO_LINK
        for step in result["steps"]:
            if step["id"] in links:
                step["outcomes"] = links[step["id"]]
    return result


def told(root: Path, ticket: str | None = None) -> str:
    kept = keep(root)
    steps = {step["id"]: step for step in kept["steps"]}
    commit = "+".join(commit[:9] for commit in kept["commits"].values())
    details: dict[str, str] = {}
    note = ""
    if ticket:
        from harness_core import step_evidence

        details = {key: step_evidence.text(rows) for key, rows in step_evidence.lookup(root, kept, ticket).items()}
        if not details:
            note = "\n" + step_evidence.NO_LINK
    if not kept["ways"]:
        return f"No way is found in {screen.name(kept['project'])} at {commit}: too few of its steps hand on data that the code names." + note
    said = [
        f"{screen.name(kept['project'])} at {commit}: {len(kept['ways'])} way{'s' * (len(kept['ways']) > 1)}, from {kept['all']:,} places where somebody or something comes in"
    ]
    for way in kept["ways"]:
        said.append(f"\n{way['name']}" + (f"\n  {way['says']}" if way["says"] else ""))
        for n, one in enumerate(way["steps"], 1):
            step = steps[one]
            part = f" · part {step['part']}" if step["part"] is not None else ""
            said.append(f"  {n}. {step['name']}  ({screen.line(step['label'], 80)})\n     {screen.name(step['at'])}{part}")
            does = [
                f"{what} {', '.join(map(screen.name, step[key]))}"
                for what, key in (("reads", "reads"), ("changes", "changes"), ("calls", "outside"))
                if step[key]
            ]
            said += [f"     {' · '.join(does)}"] if does else []
            if one in details:
                said.append(details[one])
    said.append("")
    if some := kept["beside"]:
        about = [f"{screen.line(where_map.apart(name), 40)} ({n})" for name, n in some[:BESIDE] if name]
        rest = sum(n for _, n in some[BESIDE:]) + sum(n for name, n in some[:BESIDE] if not name)
        said.append(f"Beside it, on none of these ways: {', '.join([*about, *([f'{rest} more'] if rest else [])])}.")
    if why := kept["named"].get("why_not"):
        said.append(f"The new names come from the code for now ({why}). The model will be asked again.")
    return "\n".join(said) + note


def _read(root: Path) -> Row:
    try:
        return _kept(_store(root))
    except HarnessError, OSError, ValueError:
        return {}


def ways(root: Path) -> list[Row]:
    return whole(_read(root))


def whole(kept: Mapping[str, Any]) -> list[Row]:
    steps = {step["id"]: {key: step[key] for key in ("name", "at", "kind", "label")} for step in kept.get("steps", [])}
    return [{**{key: way[key] for key in ("id", "name", "says")}, "steps": [steps[one] for one in way["steps"]]} for way in kept.get("ways", [])]


def ways_at(root: Path, places: Sequence[str]) -> dict[str, list[Row]]:
    kept = _read(root)
    if not kept:
        return {}
    steps = {step["id"]: step["name"] for step in kept["steps"]}
    of = {way["id"]: way for way in kept["ways"]}
    found: dict[str, list[Row]] = {}
    for place in dict.fromkeys(places):
        alias = next(
            (there + place[len(here) :] for here, there in kept.get("local", {}).items() if place.startswith(here)),
            place,
        )
        for name, n in kept["lies"].get(alias, ()):
            its = [steps[one] for one in of[name]["steps"]]
            around = {"before": its[n - 2] if n > 1 else "", "after": its[n] if n < len(its) else ""}
            found.setdefault(place, []).append({"way": of[name]["name"], "step": n, "of": len(its), "name": its[n - 1], **around})
    return found


class On(NamedTuple):
    said: str
    places: list[int]


def lie_on(root: Path, places: Sequence[str], ranked: bool = False) -> list[On]:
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
            others = [f"{step} ({rows[way, step]['name']})" for step in steps if step != first["step"]]
            said += f"; also step{'s' if len(others) > 1 else ''} {', '.join(others)}"
        found.append(On(said, those[way]))
    return found


def on(row: Mapping[str, Any]) -> str:
    said = f"step {row['step']} of {row['of']} of {row['way']!r}: {row['name']}"
    around = [f"{how} it {row[key]!r}" for how, key in (("before", "before"), ("after", "after")) if row[key]]
    return "; ".join([said, *around])
