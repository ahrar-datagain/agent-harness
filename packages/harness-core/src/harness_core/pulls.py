"""Our own pull requests that somebody has forgotten: who hears of it, and in which words.

`pulls_ask` finds them. A thread hears of the one that it has linked in T3, once a day and at its next turn, so nobody is
woken. `harness radar` has all of a project, and the brief in the main folder of the project as well, because the lead works
there. What is not of a project here is only counted, so that nobody reads the name of somebody else's repository."""

from __future__ import annotations

import os
import time
from collections.abc import Collection, Iterator, Mapping
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from harness_core import migration_view, neighbours
from harness_core.errors import HarnessError
from harness_core.neighbours import READY, Row, address, since

if TYPE_CHECKING:
    import sqlite3

    from harness_core.neighbours_list import World
    from harness_core.threads import Address

SECTION: Final = "pull_requests"
USUAL: Final = {"trouble_hours": 24, "quiet_days": 3, "review_days": 7}
"""Of 47 pull requests of ours that were merged 46 were so within eight hours."""
LONGEST: Final = 365
AGAIN_S: Final = 20 * 3600
"""What GitHub says is a day newer each time, give or take what a process takes to begin."""
OLD_S: Final = 2 * 86_400
KEPT_S: Final = 30 * 86_400
MOST: Final = 3
SHOWN: Final = "pulls_shown"

WHY: Final = {
    "conflicts": "has conflicts",
    "red": "has red checks",
    "draft": "is still a draft",
    "changes": "was sent back with changes to make",
    "ready": "could be merged and is not",
    "review": "is in order and waits for a review",
}


def validate(raw: Mapping[str, Any]) -> Row:
    """The ``[pull_requests]`` table: after how long without anything from us somebody is told."""
    for key, value in raw.items():
        most = LONGEST * (24 if key == "trouble_hours" else 1)
        if key not in USUAL or type(value) is not int or not 0 < value <= most:
            detail = {"key": f"{SECTION}.{key}"}
            raise HarnessError("workspace_policy_invalid", detail=detail)
    return {**USUAL, **raw}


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
        (one[0], all_.people[one]["parent"]) for one, _ in ways if one in all_.people
    ]
    if who := latest(above):
        return who, "the thread that its closed thread worked for"
    closed = linked is not None
    return None, "its thread is closed" if closed else "no thread has linked it"


def tell(
    db: sqlite3.Connection, all_: World, here: str, lying: Collection[str], now: float
) -> Iterator[tuple[str, Row]]:
    """What is to lie ready for the threads of this machine, and for `harness radar` what there is."""
    ask = "SELECT me, url, at FROM pulls"
    told = {(me, url): at for me, url, at in db.execute(ask).fetchall()}
    for (me, url), at in told.items():
        if at == READY and neighbours.slot(me) not in lying:
            # What lay ready and is gone was read.
            told[me, url] = now
    shown: list[Row] = []
    for url, row in sorted(all_.pulls.items(), key=lambda one: one[1]["since"]):
        if all_.over.get(url, 0.0) > row["asked"]:
            continue
        who, how = hearer(all_, row)
        title = neighbours.called(all_.people[who]) if who else ""
        shown.append(
            {**row, "hears": list(who) if who else [], "how": how, "of": title}
        )
        if who and who[0] == here:
            key = who[1], url
            if told.get(key, 0.0) > 0 and row["asked"] - told[key] < AGAIN_S:
                continue
            told[key] = READY
            yield who[1], {**row, "peer": "", "pull": url, "how": how}
    keep = {key: at for key, at in told.items() if at == READY or at > now - KEPT_S}
    names = {row["url"] for row in shown}
    db.execute("DELETE FROM pulls")
    db.executemany(
        "INSERT INTO pulls VALUES(?, ?, ?)",
        [(*key, at) for key, at in keep.items() if at != READY or key[1] in names],
    )
    from harness_core.neighbours_list import keep as remember

    lacks = {
        id_: why
        for id_, why in all_.lacks.items()
        if not 0 <= now - all_.covered.get(id_, 0.0) < OLD_S
    }
    said = {"rows": shown, "holds": all_.holds, "lacks": lacks, "more": all_.more}
    remember(db, now, **{SHOWN: said})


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


def told(things: list[Row], now: float) -> list[str]:
    """For the thread itself, one line for each."""
    way = "Go on with it, close it, or write `on hold until YYYY-MM-DD` into its text."
    out: list[str] = []
    for one in things[:MOST]:
        whose = {
            "its thread": "Your pull request",
            "the thread on its branch": "The pull request of your branch",
        }.get(one["how"], "The pull request of a closed thread that worked for you")
        rest = "Nothing is broken, it is only not to be forgotten."
        out.append(
            f"{whose} {_what(one, now)} {rest if one['why'] == ['review'] else way}"
        )
    if len(things) > MOST:
        out.append(
            f"{len(things) - MOST} more pull requests of yours: {neighbours.MORE}."
        )
    return out


def _of_project(state: Path, ws: Path) -> Row:
    """What `tell` has left for a project, by the repositories that lie in its folder."""
    from harness_core import radar

    with neighbours.opened(state, 0.1) as db:
        if not db:
            return {}
        kept = migration_view.kept(db, SHOWN, "offer", "pulls", "here")
    shown: Row = kept.get(SHOWN, {})
    if not shown:
        return {}
    root = Path(os.path.realpath(radar.canonical_workspace(ws)))
    gits: dict[str, str] = kept.get("offer", {}).get("ids", {})
    ids = {
        id_: Path(git).parent.name
        for git, id_ in gits.items()
        if id_ and Path(git).parent.is_relative_to(root)
    }
    return {
        "here": kept.get("here", {}).get("id", ""),
        "rows": [row for row in shown["rows"] if row["id"] in ids],
        "hold": sum(n for id_, n in shown["holds"].items() if id_ in ids),
        "lacks": sorted(
            {(ids[id_], why) for id_, why in shown["lacks"].items() if id_ in ids}
        ),
        "nowhere": sum(not row["id"] for row in shown["rows"]),
        "more": shown["more"],
    }


def of_project(state: Path, ws: Path) -> Row:
    """For `harness radar` and the brief. A list that cannot be read stops nobody, and is named there already."""
    with suppress(*neighbours.broken()):
        return _of_project(state, ws)
    return {}


def _one(row: Row, now: float) -> str:
    who = f"{row['how']} hears of it: {row['of']}" if row["hears"] else row["how"]
    return f"{_what(row, now)} {who[0].upper()}{who[1:]}."


def brief(
    state: Path, found: Row, me: Collection[str], now: float, once: bool
) -> list[str]:
    """For the lead, one line each. With `once` nobody reads the same one twice in a day."""
    rows: list[Row] = found.get("rows", [])
    if once and rows:
        mine = {(found["here"], one) for one in me}
        rows = [row for row in rows if tuple(row["hears"]) not in mine]
        rows = _not_yet(state, min(me, default=""), rows, now)
    out = [f"Forgotten pull request: {_one(row, now)}" for row in rows[:MOST]]
    if len(rows) > MOST:
        out.append(
            f"{len(rows) - MOST} more forgotten pull requests: {neighbours.MORE}."
        )
    return out


def _not_yet(state: Path, me: str, rows: list[Row], now: float) -> list[Row]:
    """Those that were not in a brief of this thread today. If that cannot be written down, it is said once too often."""
    who = f"brief\t{me}"
    with suppress(*neighbours.broken()), neighbours.writing(state, 0.1) as db:
        ask = "SELECT url FROM pulls WHERE me = ? AND at > ?"
        done = {url for (url,) in db.execute(ask, (who, now - AGAIN_S))}
        new = [row for row in rows if row["url"] not in done]
        db.executemany(
            "INSERT OR REPLACE INTO pulls VALUES(?, ?, ?)",
            [(who, row["url"], now) for row in new[:MOST]],
        )
        return new
    return rows


def render(found: Row, now: float | None = None) -> list[str]:
    """For `harness radar`: all of the project, and what nobody can know."""
    if not found:
        return []
    now = time.time() if now is None else now
    rows = found["rows"]
    out = [f"Forgotten pull requests: {len(rows)}"] if rows else []
    out += [f"  * {_one(row, now)}" for row in rows]
    if found["hold"]:
        out.append(f"Pull requests on hold: {found['hold']}")
    if found["nowhere"]:
        out.append(
            f"Forgotten pull requests in repositories of no project here: {found['nowhere']}"
        )
    if found["more"]:
        out.append(f"Open pull requests that nobody has looked at: {found['more']}")
    out += [
        f"Pull requests of {name} are not looked at: {why}"
        for name, why in found["lacks"]
    ]
    return out
