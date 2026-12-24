"""Our own pull requests that somebody has forgotten: who hears of it, and in which words.

`pulls_ask` finds them. A thread hears of the one that it has linked in T3, once a day and at its next turn, so nobody is
woken. `harness radar` has all of a project, and the brief in the main folder of the project as well, because the lead works
there. What is not of a project here is only counted, so that nobody reads the name of somebody else's repository."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Collection, Iterator, Mapping
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from harness_core import files, migration_view, neighbours
from harness_core.errors import HarnessError
from harness_core.neighbours import READY, Row, address, since

if TYPE_CHECKING:
    import sqlite3

    from harness_core.neighbours_list import World
    from harness_core.threads import Address

SECTION: Final = "pull_requests"
USUAL: Final = {"trouble_hours": 24, "quiet_days": 3, "review_days": 7, "old_days": 60}
"""Of 47 pull requests of ours that were merged 46 were so within eight hours. What is older than the last one stands in one
line together: nobody does something about each of them, and in lines of their own they would hide the others."""
FOR_GOOD: Final = 9e10
LONGEST: Final = 365
AGAIN_S: Final = 20 * 3600
"""Nobody hears the same one again before that, and only if GitHub was asked meanwhile. What was seen yesterday may be
repaired today."""
OLD_S: Final = 2 * 86_400
KEPT_S: Final = 30 * 86_400
MOST: Final = 3
SHOWN: Final = "pulls_shown"
_OLD: Final = "old"

WHY: Final = {
    "conflicts": "has conflicts",
    "red": "has red checks",
    "draft": "is still a draft",
    "changes": "was sent back with changes to make",
    "ready": "could be merged and is not",
    "review": "waits for a review",
    "approved": "is approved and waits for somebody who may merge it",
}
OTHERS: Final = ("review", "approved")


def validate(raw: Mapping[str, Any]) -> Row:
    """The ``[pull_requests]`` table: after how long without anything from us somebody is told."""
    for key, value in raw.items():
        most = LONGEST * (24 if key == "trouble_hours" else 1)
        if key not in USUAL or type(value) is not int or not 0 < value <= most:
            detail = {"key": f"{SECTION}.{key}"}
            raise HarnessError("workspace_policy_invalid", detail=detail)
    return {**USUAL, **raw}


def end_of(day: str) -> float:
    """The end of a day such as 2027-01-15. In UTC, so that it is the same day on machines in several countries."""
    try:
        end = date.fromisoformat(day) + timedelta(1)
        ends = datetime.combine(end, datetime.min.time(), UTC).timestamp()
    except OverflowError:
        ends = FOR_GOOD
    if ends >= FOR_GOOD:
        raise ValueError("too far away")
    return ends


def day_of(ends: float) -> str:
    """The day that somebody has named, from its end."""
    return str(datetime.fromtimestamp(ends - 1, UTC).date())


# ---- What somebody has said to leave alone ------------------------------------------------------------------------------


def left_file(state: Path) -> Path:
    return state / "pulls" / "left.json"


def left(state: Path) -> dict[str, list[float]]:
    """By address until when, and when that was said. In a file of its own: the list can be read anew, and this cannot.
    One that is damaged is an error in any form, so that nobody takes it for an empty one and writes over it."""
    try:
        said: object = json.loads(left_file(state).read_bytes())
    except FileNotFoundError:
        return {}

    def fits(both: object) -> bool:
        if not isinstance(both, list) or len(times := cast(list[object], both)) != 2:
            return False
        # That leaves out what is no number as well.
        return all(type(one) in (int, float) and abs(cast(float, one)) <= FOR_GOOD for one in times)  # fmt: skip

    if not isinstance(said, dict) or not all(map(fits, cast(Row, said).values())):
        raise ValueError(f"{left_file(state)} is damaged")
    return cast(dict[str, list[float]], said)


def leave(state: Path, urls: Collection[str], until: float, now: float) -> None:
    """Say nothing more of these until then. A time that is over takes it back."""
    at = left_file(state)
    files.ensure_private_dir(at.parent, base=state)
    with files.exclusive_lock(at.with_suffix(".lock")):
        said = {**left(state), **{url: [until, now] for url in urls}}
        files.atomic_write(at, json.dumps(said).encode())
    # The next look says it to the other machines, and takes away what lies ready.
    if neighbours.wants(state, str(Path.home()), now):
        neighbours.begin()


# ---- Who hears of it ----------------------------------------------------------------------------------------------------


def _open(all_: World, who: Address) -> bool:
    """A thread that reads what it is told. A child that has done its task has no next turn."""
    return who in all_.people and not all_.people[who]["finished"]


def hearer(all_: World, row: Row) -> tuple[Address | None, str]:
    """Which thread is told, on whichever machine it is, and what to say of it. All machines find the same one: whoever has
    linked it, else an open thread on the same branch, else the one that the closed thread worked for."""
    from harness_core import threads

    linked = all_.linked.get(row["url"])
    ways = [
        (threads.follow(all_.moved, address(who)), kind) for who, kind in linked or ()
    ]

    def latest(of: Collection[Address]) -> Address | None:
        there = [who for who in of if _open(all_, who)]
        return max(there, key=lambda who: (all_.people[who]["last"], who), default=None)

    if who := latest([one for one, kind in ways if kind == "thread"]):
        return who, "its thread"
    same = [
        who
        for who, about in all_.people.items()
        if about["own"]
        and about["branch"] == row["branch"]
        and row["id"] in about["repos"]
        and row["id"]
    ]
    if who := latest(same):
        return who, "the thread on its branch"
    above = [one for one, kind in ways if kind == "parent"]
    above += [
        threads.follow(all_.moved, (one[0], all_.people[one]["parent"]))
        for one, _ in ways
        if one in all_.people
    ]
    if who := latest(above):
        return who, "the thread that its closed thread worked for"
    closed = linked is not None
    return None, "its thread is closed" if closed else "no thread has linked it"


def tell(
    db: sqlite3.Connection,
    state: Path,
    all_: World,
    here: str,
    lying: Collection[str],
    now: float,
) -> Iterator[tuple[str, Row]]:
    """What is to lie ready for the threads of this machine, and for `harness radar` what there is."""
    ask = "SELECT me, url, at FROM pulls"
    told = {(me, url): at for me, url, at in db.execute(ask).fetchall()}
    # What lay ready and is gone was read, and the hook has left the time.
    gone = [
        key
        for key, at in told.items()
        if at == READY and neighbours.slot(key[0]) not in lying
    ]
    times = {me: neighbours.read_at(state, me) or now for me in {me for me, _ in gone}}
    told |= {(me, url): times[me] for me, url in gone}
    shown: list[Row] = []
    lies: set[tuple[str, str]] = set()
    # The latest first: something can still be done about it.
    for url, row in sorted(all_.pulls.items(), key=lambda one: -one[1]["since"]):
        if all_.over.get(url, 0.0) > row["asked"]:
            continue
        row = {**row, "left": all_.left.get(url, (0.0, 0.0))}
        # Also for one that is left alone. It can come back at any time, and then it is shown before the next look.
        who, how = hearer(all_, row)
        title = neighbours.called(all_.people[who]) if who else ""
        shown.append(
            {**row, "hears": list(who) if who else [], "how": how, "of": title}
        )
        if who and who[0] == here and row["left"][1] <= now:
            key = who[1], url
            at = told.get(key, 0.0)
            if at > 0 and (row["asked"] <= at or 0 <= now - at < AGAIN_S):
                continue
            told[key] = READY
            lies.add(key)
            yield who[1], {**row, "peer": "", "pull": url, "how": how}
    # What no longer lies ready was not read.
    keep = [
        (*key, at)
        for key, at in told.items()
        if (key in lies if at == READY else at > now - KEPT_S)
    ]
    db.execute("DELETE FROM pulls")
    db.executemany("INSERT INTO pulls VALUES(?, ?, ?)", keep)
    from harness_core.neighbours_list import keep as remember

    lacks = {
        id_: why
        for id_, why in all_.lacks.items()
        if not 0 <= now - all_.covered.get(id_, 0.0) < OLD_S
    }
    said = {"rows": shown, "holds": all_.holds, "lacks": lacks, "more": all_.more}
    remember(db, now, **{SHOWN: {**said, "covered": all_.covered}})


# ---- What is said -------------------------------------------------------------------------------------------------------


def _what(row: Row, now: float) -> str:
    """What is wrong with it and how old that is. Never that somebody else is late: we only speak of ourselves."""
    said = " and ".join(WHY[why] for why in row["why"])
    ago = since(now - row["since"])
    text = f"{row['url']} {neighbours.called(row)} {said}. No commit or comment from us for {ago}"
    if (old := now - row["asked"]) > 3600:
        text += f", seen {since(old)} ago"
    wrong = " The date behind `on hold until` cannot be read." if row["date"] else ""
    return f"{text}.{wrong}"


def _old(rows: Collection[Row], whose: str) -> list[str]:
    """All that are very old, in one line."""
    if not (days := [row["old"] for row in rows if row["old"]]):
        return []
    many = "1 forgotten pull request" if len(days) == 1 else f"{len(days)} forgotten pull requests"  # fmt: skip
    verb = "is" if len(days) == 1 else "are"
    return [f"{many}{whose} {verb} older than {min(days)} days: `harness radar pulls`."]


def told(things: list[Row], now: float) -> list[str]:
    """For the thread itself, one line for each."""
    way = "Go on with it, close it, or write `on hold until YYYY-MM-DD` into its text."
    out: list[str] = []
    old, things = things, [one for one in things if not one["old"]]
    for one in things[:MOST]:
        whose = {
            "its thread": "Your pull request",
            "the thread on its branch": "The pull request of your branch",
        }.get(one["how"], "The pull request of a closed thread that worked for you")
        rest = "It is only said so that nobody forgets it."
        waits = one["why"][0] in OTHERS
        out.append(f"{whose} {_what(one, now)} {rest if waits else way}")
    if len(things) > MOST:
        out.append(
            f"{len(things) - MOST} more pull requests of yours: `harness radar pulls`."
        )
    return out + _old(old, " of yours")


def _of_project(state: Path, ws: Path) -> Row:
    """What `tell` has left for a project, by the repositories that lie in its folder."""
    from harness_core import own_changes, radar, threads

    with neighbours.opened(state, 0.1) as db:
        if not db:
            return {}
        kept = migration_view.kept(db, SHOWN, "offer", "pulls", "here")
    # Every look leaves it, also if there is nothing in it.
    if not (shown := kept.get(SHOWN, {})):
        return {}
    offer: Row = kept.get("offer", {})
    root = Path(os.path.realpath(radar.canonical_workspace(ws)))
    # A folder of several can have only a link to one of them.
    roots = [root, *map(Path, own_changes.linked(root))]
    unread: list[str] = offer.get("unread", [])
    gits: dict[str, str] = {**offer.get("ids", {}), **dict.fromkeys(unread, "")}
    # Two checkouts can be of one repository. That one is asked for once.
    same: dict[str, list[str]] = {}
    for git, id_ in sorted(gits.items(), key=lambda one: Path(one[0]).parent):
        if any(Path(git).is_relative_to(at) for at in roots):
            same.setdefault(id_ or git, []).append(git)
    now, last = time.time(), kept.get("pulls", {})

    def why(git: str) -> str:
        """Why nobody asks for this checkout. It says when that was seen, unless it is seen all the time."""
        if git in unread:
            return "Git cannot read it"
        if not gits[git]:
            return "there is no commit yet"
        if Path(git).name != ".git":
            return "it has no checkout of its own"
        if git in last.get("only_here", ()):
            return f"there was no remote on GitHub {since(now - last['tried'])} ago"
        return ""

    repos: dict[str, Row] = {}
    for id_, its in same.items():
        whys = [why(git) for git in its]
        name, *also = [
            threads.one_line((way.parent if way.name == ".git" else way).name, 80)
            for way in map(Path, its)
        ]
        repos[id_] = {
            **{"name": name, "also": also, "asked": shown["covered"].get(id_, 0.0)},
            **{"lacks": shown["lacks"].get(id_, "")},
            # One of several is enough to ask for all.
            "none": whys[0] if all(whys) else "",
        }
    off: list[str] = [] if repos else offer.get("off", [])
    # What was said here just now counts at once, also before the next look.
    mine, damaged = dict[str, list[float]](), ""
    try:
        mine = left(state)
    except OSError, ValueError:
        # Then more is shown than somebody wants, and nothing is missing.
        damaged = str(left_file(state))
    rows = list[Row]()
    for row in shown["rows"]:
        if row["id"] in repos:
            until, at = mine.get(row["url"], (0.0, 0.0))
            # Whoever has said something last, here or on another machine.
            _, until = max((at, until), tuple(row["left"]))
            rows.append({**row, "until": until if until > now else 0.0})
    return {
        "here": kept.get("here", {}).get("id", ""),
        "rows": [row for row in rows if not row["until"]],
        "left": [row for row in rows if row["until"]],
        "damaged": damaged,
        "off": any(radar.canonical_workspace(Path(one)) == root for one in off),
        "repos": [{"id": id_, **about} for id_, about in repos.items()],
        "hold": sum(n for id_, n in shown["holds"].items() if id_ in repos),
        "nowhere": sum(not row["id"] for row in shown["rows"]),
        "more": shown["more"],
    }


def of_project(state: Path, ws: Path) -> Row:
    """For `harness radar` and the brief. A list that cannot be read stops nobody."""
    try:
        return _of_project(state, ws)
    except neighbours.broken() as exc:
        return {"trouble": neighbours.why(exc)}


def _one(row: Row, now: float) -> str:
    who = f"{row['how']} hears of it: {row['of']}" if row["hears"] else row["how"]
    return f"{_what(row, now)} {who[:1].upper()}{who[1:]}."


def brief(
    state: Path, found: Row, me: Collection[str], now: float, once: bool
) -> list[str]:
    """For the lead, one line each. With `once` nobody reads the same one twice in a day."""
    rows: list[Row] = found.get("rows", [])
    if once and rows:
        mine = {(found["here"], one) for one in me}
        rows = [row for row in rows if tuple(row["hears"]) not in mine]
        rows = _not_yet(state, min(me, default=""), rows, now)
    old, rows = rows, [row for row in rows if not row["old"]]
    out = [f"Forgotten pull request: {_one(row, now)}" for row in rows[:MOST]]
    if len(rows) > MOST:
        out.append(
            f"{len(rows) - MOST} more forgotten pull requests: `harness radar pulls`."
        )
    return out + _old(old, "")


def _not_yet(state: Path, me: str, rows: list[Row], now: float) -> list[Row]:
    """Those that were not in a brief of this thread today. If that cannot be written down, it is said once too often."""
    who = f"brief\t{me}"
    with suppress(*neighbours.broken()), neighbours.writing(state, 0.1) as db:
        ask = "SELECT url FROM pulls WHERE me = ? AND at > ?"
        done = {url for (url,) in db.execute(ask, (who, now - AGAIN_S))}
        new = [row for row in rows if row["url"] not in done and not row["old"]]
        # All that are very old are one line, so they are written down as one.
        old = [row for row in rows if row["old"] and _OLD not in done]
        said = [row["url"] for row in new[:MOST]] + ([_OLD] if old else [])
        db.executemany(
            "INSERT OR REPLACE INTO pulls VALUES(?, ?, ?)",
            [(who, url, now) for url in said],
        )
        return new + old
    return rows


def render(found: Row, now: float | None = None) -> list[str]:
    """For `harness radar`: all of the project, and what nobody can know. That the list cannot be read is said there."""
    if "rows" not in found:
        return []
    now = time.time() if now is None else now
    rows = [row for row in found["rows"] if not row["old"]]
    out = [f"Forgotten pull requests: {len(rows)}"] if rows else []
    out += [f"  * {_one(row, now)}" for row in rows]
    out += _old(found["rows"], "")
    return out + _numbers(found)


def listing(found: Row, now: float) -> list[str]:
    """For `harness radar pulls`: each one, also the very old ones and those that are left alone."""
    if "rows" not in found:
        return [found.get("trouble", "GitHub has not been asked yet.")]
    out = _asked(found, now)
    out += [f"  * {_one(row, now)}" for row in found["rows"]]
    for row in found["left"]:
        good = row["until"] >= FOR_GOOD
        how = "for good" if good else f"until {day_of(row['until'])}"
        out.append(f"  * {row['url']} {neighbours.called(row)} is left alone {how}.")
    if found["rows"]:
        out.append(
            "To leave one alone: `harness radar pulls leave URL --until YYYY-MM-DD`, or `--for-good`."
        )
    elif not found["left"] and any(one["asked"] for one in found["repos"]):
        out.append("No pull request of ours is forgotten.")
    return out + _numbers(found)


def _asked(found: Row, now: float) -> list[str]:
    """What became of each repository of the project, so that none of them is missing without a word."""
    lines: dict[str, list[str]] = {}
    for one in found["repos"]:
        if one["asked"]:
            how = f"GitHub was asked {since(now - one['asked'])} ago for"
        elif one["lacks"]:
            # That is said with the numbers, in `harness radar` as well.
            continue
        else:
            how = one["none"] and f"Not asked for, because {one['none']}:"
        also = f" (also in {migration_view.listed(one['also'])})" if one["also"] else ""
        name = f"{one['name']}{also}"
        lines.setdefault(how or "GitHub has not been asked yet for", []).append(name)
    if found["off"]:
        return ["GitHub is not asked for this project, because it is switched off."]
    if not found["repos"]:
        return ["No repository of a project in T3 is known here."]
    return [f"{how} {migration_view.listed(its, 20)}." for how, its in lines.items()]


def _numbers(found: Row) -> list[str]:
    out: list[str] = []
    if found["left"]:
        out.append(f"Pull requests left alone: {len(found['left'])}")
    if found["hold"]:
        out.append(f"Pull requests on hold: {found['hold']}")
    if found["nowhere"]:
        out.append(
            f"Forgotten pull requests in repositories of no project here: {found['nowhere']}"
        )
    if found["more"]:
        out.append(f"Open pull requests that nobody has looked at: {found['more']}")
    out += [
        f"Pull requests of {one['name']} are not looked at: {one['lacks']}"
        for one in found["repos"]
        if one["lacks"]
    ]
    if found["damaged"]:
        out.append(
            f"Which ones are to be left alone cannot be read: {found['damaged']}"
        )
    return out
