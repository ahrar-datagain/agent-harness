"""What one agent sees of everybody's migrations, from the map that `migration_map` has kept.

A turn reads this. So it imports little, asks Git nothing and waits for nobody."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import defaultdict
from collections.abc import Collection, Generator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from harness_core import files

if TYPE_CHECKING:
    import sqlite3

type Row = dict[str, Any]
_DDL: Final = """
CREATE TABLE IF NOT EXISTS facts(
  reader TEXT NOT NULL, oid TEXT NOT NULL, said TEXT NOT NULL, PRIMARY KEY(reader, oid)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kept(
  name TEXT PRIMARY KEY, at REAL NOT NULL, said TEXT NOT NULL
) STRICT, WITHOUT ROWID;
"""
FOLDERS: Final = ("alembic/versions", "migrations/versions")
"""Where a repository that nobody has read yet can have migrations. The same as in `sensors`, which a turn need not load."""
FRESH_S: Final = 60
CHANGED_S: Final = 10
LIMIT_S: Final = 0.5
MORE: Final = "see `harness migration status`"
# First what goes wrong when branches are joined, then copies that are old, then what is only good to know.
_ORDER: Final = "clash own numbers function out changed parent older table".split()


def store(state: Path, git: Path) -> Path:
    """Where the map of a repository is kept. All its checkouts share the Git folder, so they share the map."""
    name = hashlib.sha256(os.fsencode(git)).hexdigest()[:24]
    return state / "migrations" / f"{name}.sqlite3"


@contextmanager
def writing(state: Path, at: Path, wait: float = 5) -> Generator[sqlite3.Connection]:
    files.ensure_private_dir(at.parent, base=state)
    with closing(
        files.open_sqlite(at, write=True, timeout=wait, isolation_level=None)
    ) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(_DDL)
        at.chmod(0o600)
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")


@contextmanager
def opened(at: Path, wait: float = 1) -> Generator[sqlite3.Connection | None]:
    """What is kept, or nothing: also where whoever made the file was ended before anything was in it."""
    if not at.is_file():
        yield None
        return
    with closing(files.open_sqlite(at, timeout=wait)) as db:
        made = "SELECT count(*) FROM sqlite_schema WHERE name IN ('facts', 'kept')"
        yield db if db.execute(made).fetchone()[0] == 2 else None


def kept(db: sqlite3.Connection, *names: str) -> Row:
    ask = "SELECT name, said FROM kept WHERE name IN (SELECT value FROM json_each(?))"
    return {
        name: json.loads(said) for name, said in db.execute(ask, (json.dumps(names),))
    }


def listed(names: Sequence[str], most: int = 3) -> str:
    """Names in one breath: the first few, and how many more there are."""
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return ", ".join(names[:most]) + more


def order(revision: str) -> tuple[int, str]:
    digits = re.match("[0-9]*", revision)
    return (len(digits[0]) if digits else 0, revision)


def place_of(m: Row, folder: str) -> str:
    """The branch or worktree that a folder lies in."""
    places = [
        (len(p["checkout"]), name) for name, p in m["places"].items() if p["checkout"]
    ]
    inside = [
        (n, p)
        for n, p in places
        if Path(folder).is_relative_to(m["places"][p]["checkout"])
    ]
    return max(inside, default=(0, ""))[1]


def part(m: Row, place: str) -> Row:
    """What of the map one branch or worktree is told. The rest a turn need not read."""
    here = [r for r in m["migrations"] if place and place in r["places"]]
    numbers = {r["number"] for r in here}
    above = {parent for r in here for parent in r["parents"]}
    near = [
        r
        for r in m["migrations"]
        if r["number"] in above or (r["places"] and numbers & {*r["parents"]})
    ]
    same = ("folder", "at", "lines", "next", "reserved", "writing", "went")
    return {k: m[k] for k in same} | dict(
        migrations=here + [r for r in near if r not in here],
        warnings=[
            w for w in _sorted(m) if place and place in (*w["places"], w.get("owner"))
        ],
        dropped=[
            d
            for d in m["dropped"]
            if place
            and (
                d["place"] == place or any(n.endswith(f" on {place}") for n in d["now"])
            )
        ],
        places={place: m["places"][place]} if place else {},
    )


def four(m: Row, me: Collection[str]) -> Row:
    """Before mine, mine, after mine, next free, and what does not fit together with others. From one part of the map."""
    place = next(iter(m["places"]), "")
    rows = [r for r in m["migrations"] if r["places"]]
    here = [r for r in rows if place in r["places"]]
    # In a checkout that several share, whoever is named for a file has it.
    branch = place and "/" + (m["places"][place]["branch"] or "?")
    shared = place and any(f"/{line['ref']}".endswith(branch) for line in m["lines"])
    mine = [
        r
        for r in here
        if r["owner"] == place
        and not (shared and r["threads"] and not {*me} & {*r["threads"]})
    ]
    others = [r for r in here if r not in mine]
    numbers = {r["number"] for r in mine or others}
    parents = {parent for r in mine or others for parent in r["parents"]}
    where = {r["number"]: r["owner"] or listed(r["places"], 1) for r in rows}
    where |= {r["number"]: r["where"] for r in m["migrations"] if not r["places"]}
    after = [r for r in rows if r not in here and numbers & {*r["parents"]}]
    return dict(
        before=[
            f"{n} ({where.get(n, 'nowhere')})"
            for n in sorted(parents - numbers, key=order)
        ],
        mine=_chain(mine),
        reserved=[
            s["revision"]
            for s in m["reserved"]
            if s["owner_thread"] in me and not s["now"]
        ],
        others=_chain(others),
        after=[f"{r['number']} ({where[r['number']]})" for r in after],
        next=m["next"],
        red=[say(w, place) for w in m["warnings"] if w["red"]],
        plain=[say(w, place) for w in m["warnings"] if not w["red"]]
        + [*map(say_dropped, m["dropped"])],
    )


def _sorted(m: Row) -> list[Row]:
    return sorted(
        m["warnings"], key=lambda w: (_ORDER.index(w["kind"]), order(w["number"]))
    )


def _chain(rows: Sequence[Row]) -> list[str]:
    """Numbers in the order in which they follow each other."""
    left: dict[str, set[str]] = {}
    for row in sorted(rows, key=lambda r: order(r["number"])):
        left.setdefault(row["number"], set()).update(row["parents"])
    found: list[str] = []
    while left:
        ready = next(
            (n for n, up in left.items() if not up & left.keys()), next(iter(left))
        )
        found.append(ready)
        del left[ready]
    return found


def last_of(m: Row, place: str) -> str:
    """The migration that a new one on this branch has to follow, if the branch has any that is not out already."""
    rows = [r for r in m["migrations"] if place in r["places"] and not r["out"]]
    return _chain(rows)[-1] if rows else ""


def moved_on(at: Path, folder: str, number: str) -> None:
    """A number was given out: whoever reads what is kept sees the one after it, before the map is read again."""
    import sqlite3

    # Where the store is busy the next reading brings it.
    with suppress(OSError, sqlite3.Error), writing(at.parent.parent, at, 1) as db:
        told = json.dumps(kept(db, "next").get("next", {}) | {folder: number})
        db.execute("UPDATE kept SET said = ? WHERE name = 'next'", (told,))


def say(w: Row, place: str = "") -> str:
    """One sentence about what does not fit. With a place it speaks to whoever works there."""
    number, name = w["number"], f"{w['number']} {w['name']}".strip()
    here = place in w["places"]
    on = "your branch" if here else listed([p for p in w["places"] if p != place])
    match w["kind"]:
        case "clash":
            return f"{number} is two different migrations: {' and '.join(w['sides'])}"
        case "own":
            return f"you have two migrations under {number}, give one another number: {' and '.join(w['sides'])}"
        case "numbers":
            many = (
                f"{len(w['numbers'])} numbers"
                if w["red"]
                else "its number and its placeholder"
            )
            return f"{w['name'] or 'one migration'} is there under {many}: {', '.join(w['numbers'])}"
        case "out":
            return f"{name} on {on} is on the line as {w['to']} ({w['where']}), take it out"
        case "changed":
            return f"{name} is on the line ({w['where']}), and {on} has other content under it"
        case "parent":
            what = f"is {w['to']} by now" if w["to"] else "is on no line and no branch"
            return f"{name} on {on} follows {w['parent']}, which {what}"
        case "older":
            newer = (
                "yours"
                if w["by"] == place
                else w["by"] or "one from a branch that is deleted"
            )
            if w["parents"] is not None:
                return f"{name} on {on} follows another parent than {newer} ({listed(w['parents'])})"
            return f"{name} on {on} is older than {newer}"
        case kind:
            does = "written" if kind == "function" else "changed"
            what = f"{kind}{'s' * (len(w['names']) > 1)} {listed(w['names'])}"
            verb = "are" if len(w["names"]) > 1 else "is"
            others = [
                who for who in w["who"] if not (here and who.endswith(f"({place})"))
            ]
            also = "also " if here else ""
            return f"{what} {verb} {also}{does} by {listed(others, 6)}, and nobody follows the other"


def say_dropped(d: Row) -> str:
    gone = (
        f"was on {d['place']}, which is deleted"
        if d["deleted"]
        else f"is no longer on {d['place']}"
    )
    now = f"it is {' and '.join(d['now'])}" if d["now"] else "and is on no branch"
    return f"{d['number']} {d['name']}".strip() + f" {gone}, {now}"


def in_line(mine: Row, m: Row) -> str:
    """The four things in one line."""
    parts = [("none of yours, last", _ends(m)), ("being written", listed(m["writing"]))]
    if mine["mine"] or mine["others"] or mine["reserved"]:
        parts = [
            ("before yours", ", ".join(mine["before"])),
            ("yours", " > ".join(mine["mine"])),
            ("reserved by you", ", ".join(mine["reserved"])),
            ("on your branch from others", " > ".join(mine["others"])),
            ("after yours", listed(mine["after"])),
        ]
    return " · ".join(
        [*(f"{a} {b}" for a, b in parts if b), f"next free {mine['next']}"]
    )


def _ends(m: Row) -> str:
    return ", ".join(
        f"{line['label']} {listed(line['heads']) or 'nothing'}" for line in m["lines"]
    )


def render(m: Row, place: str, me: Collection[str], whole: bool = False) -> str:
    """The map as text. For an agent what concerns it, and with `whole` everything."""
    own = part(m, place)
    mine = four(own, me)
    rows = [r for r in m["migrations"] if r["places"]]
    red = [w for w in _sorted(m) if w["red"]]
    refs = ", ".join(line["ref"] for line in m["lines"])
    out = [
        f"{m['repo']} · {m['folder']} · {_ends(m)} ({refs}) · next free {mine['next']}"
    ]
    out.append(f"You ({place or 'on no branch here'}): {in_line(mine, own)}")
    if not whole:
        out += [f"  RED {text}" for text in mine["red"]] + [
            f"  {text}" for text in mine["plain"]
        ]
        counts = f"{len(red)} red, {len(rows)} open, {len(m['unread'])} not read"
        return "\n".join(
            [*out, f"In the whole repository: {counts}. `--all` shows them."]
        )
    texts = {
        "out": "take out {number}, it is {to} on the line",
        "changed": "{number} has other content than on the line",
        "parent": "{number} follows {parent}, which is {to}",
        "older": "{number} (newer: {by})",
    }
    # What goes wrong when branches are joined, old copies, and those on branches that nobody works in.
    blocks: list[dict[str, list[str]]] = [
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    ]
    for w in red:
        words = {"to": "nowhere", "by": "a branch that is deleted"} | {
            k: v for k, v in w.items() if v
        }
        for p in w["places"] if w["kind"] in texts else ():
            idle = w["kind"] == "older" and m["places"][p]["idle"]
            blocks[idle + (w["kind"] == "older")][p].append(
                texts[w["kind"]].format(**words)
            )
    wrong, old, left = [[f"{p}: {' · '.join(b[p])}" for p in sorted(b)] for b in blocks]
    old += [f"and {len(left)} branches nobody works in"] if left else []
    plain = [say(w) for w in _sorted(m) if not w["red"] and w["kind"] != "own"]
    slots = [
        (s, f"is {s['now']}" if s["now"] else "no file yet") for s in m["reserved"]
    ]
    for title, said in {
        "RED, goes wrong when branches are joined": [
            say(w) for w in red if w["kind"] not in texts
        ]
        + wrong,
        "RED, old copies": old,
        "Also": plain + [say_dropped(d) for d in m["dropped"]],
        "Open": [
            _open(r) for number in _chain(rows) for r in rows if r["number"] == number
        ],
        "Reserved": [
            f"{s['revision']} {s['slug']}".rstrip() + f" · {now} · {s['owner_thread']}"
            for s, now in slots
        ],
        "Not read": m["unread"],
    }.items():
        out += (
            [f"{title} ({len(said)})", *(f"  {text}" for text in said)] if said else []
        )
    return "\n".join(out)


def _open(r: Row) -> str:
    changed = time.strftime("%d %b %H:%M", time.localtime(r["written"])).lstrip("0")
    parts = [
        f"{r['number']}{' (placeholder)' * r['placeholder']} {r['name']}".rstrip(),
        f"follows {listed(r['parents']) or 'nothing'}",
        f"of {r['owner'] or 'nobody knows whom'}",
        f"on {listed(r['places'])}" if r["places"] != [r["owner"]] else "",
        r["unit"],
        listed(r["threads"], 2),
        f"changed {changed}",
        f"not committed on {listed(r['loose'])}" if r["loose"] else "",
        f"tables {listed(r['tables'], 5)}" if r["tables"] else "",
        f"functions {listed(r['functions'], 5)}" if r["functions"] else "",
    ]
    return " · ".join(filter(None, parts))


def checkouts(folder: Path) -> list[tuple[Path, Path]]:
    """The checkouts that a folder lies in or holds, each with its Git folder. Read from files, without Git."""

    def found(at: Path) -> list[tuple[Path, Path]]:
        dot = at / ".git"
        try:
            if not dot.is_dir():
                slot = at / dot.read_text().removeprefix("gitdir:").strip()
                shared = slot / "commondir"
                dot = slot / shared.read_text().strip() if shared.exists() else slot
            return [(at, dot.resolve(strict=True))]
        except OSError:
            return []

    if not folder.is_dir():
        return []
    for at in (folder, *folder.parents):
        if os.path.lexists(at / ".git"):
            return found(at)
    return [
        one
        for name in sorted(os.listdir(folder))
        if name[0] != "."
        for one in found(folder / name)
    ]


def _begin(folder: Path) -> None:
    """Read the map again in the background. Whoever started it does not wait."""
    import subprocess
    import sys

    load = "import sys; sys.path.append(sys.argv[1]); from harness_core.migration_map import reader; reader()"
    python = [sys.executable, "-I", "-S", "-B", "-c", load]
    away = subprocess.DEVNULL
    subprocess.Popen(
        [*python, str(Path(__file__).parents[1]), str(folder)],
        **dict.fromkeys(("stdin", "stdout", "stderr"), away),
        cwd="/",
        start_new_session=True,
    )


def _note(state: Path, file: Path, who: str, news: Row, now: float, gap: float) -> bool:
    """Keep what this agent has read, and say whether it is the one to start the reader.

    Of many turns at one moment one gets that, and their clocks can differ a little. Where the store is busy nothing is
    kept: then the next turn says everything once more."""
    import sqlite3

    keep = "INSERT INTO kept(name, at, said) VALUES(?1, ?2, ?3) ON CONFLICT(name) DO UPDATE SET at = ?2, said = ?3"
    try:
        with writing(state, file, 0.1) as db:
            db.execute(keep, (who, now, json.dumps(news)))
            first = f"{keep} WHERE at NOT BETWEEN ?2 - ?4 AND ?2 + ?4"
            return bool(gap and db.execute(first, ("asked", now, "{}", gap)).rowcount)
    except sqlite3.OperationalError:
        return False


def _changed_since(m: Row) -> list[str]:
    """Migrations that were written into one's own folder after the map was read."""
    at = Path(
        next((p["checkout"] for p in m["places"].values()), "") or "/nowhere",
        m["folder"],
    )
    if not at.is_dir():
        return []
    # New files change the folder. The others are looked at one by one.
    new = at.stat().st_mtime > m["at"]
    names = (
        os.listdir(at) if new else [r["file"] for r in m["migrations"] if r["places"]]
    )
    files_ = [at / name for name in sorted(names) if name.endswith(".py")]
    return [f.name for f in files_ if f.is_file() and f.stat().st_ctime > m["at"]]


def _told(
    state: Path, at: Path, git: Path, who: str = ""
) -> tuple[list[Row] | None, Row]:
    """What is kept for one checkout, and what this agent has read of it. None where nobody has read a map."""
    mine = f"at:{at.resolve()}"
    with opened(store(state, git), 0.1) as db:
        found = kept(db, mine, "at:", "next", who) if db else {}
    parts: list[Row] | None = found.get(mine, found.get("at:"))
    for m in parts or ():
        m["next"] = found["next"][m["folder"]]
    return parts, found.get(who, {})


def turn(state: Path, folder: Path, me: Collection[str], now: float) -> str:
    """What an agent reads at the start of a turn: at most three lines, and nothing where there are no migrations."""
    who = "seen:" + min(me, default="")
    out: list[str] = []
    for at, git in checkouts(folder):
        parts, seen = _told(state, at, git, who)
        if parts is None and not any((at / name).is_dir() for name in FOLDERS):
            continue
        news: Row = {}
        gap = FRESH_S
        for m in parts or ():
            news[m["folder"]], said = _tell(m, me, seen.get(m["folder"]), now)
            if changed := _changed_since(m):
                gap = CHANGED_S
                said = said or [f"Migrations: next free {m['next']}"]
                said[-1] += f" · changed here since then, being read: {listed(changed)}"
            out += said
        due = not parts or now - parts[0]["at"] > gap or gap == CHANGED_S
        if (due or news != seen) and _note(
            state, store(state, git), who, news, now, gap * due
        ):
            _begin(at)
    return "\n".join(out[:3])


def _tell(
    m: Row, me: Collection[str], seen: Row | None, now: float
) -> tuple[Row, list[str]]:
    """What to remember, and the lines: all of them if something is new, otherwise one."""
    mine = four(m, me)
    own = any(mine[key] for key in ("mine", "others", "reserved", "red", "plain"))
    state = (
        {**mine, "ends": _ends(m)} if own else {"next": mine["next"], "ends": _ends(m)}
    )
    text = f"Migrations: {in_line(mine, m)}"
    if state == seen:
        red = f" · RED: {len(mine['red'])} open, {MORE}" if mine["red"] else ""
        return state, [text + red] if own else []
    minutes = int(max(0, now - m["at"])) // 60
    out = [f"{text} · read {f'{minutes} min ago' if minutes else 'just now'}"]
    if seen and own and (news := _news(m, seen, state)):
        out.insert(0, f"Migrations, since your last turn: {news}")
    if said := mine["red"] or mine["plain"]:
        more = f" · {len(said) - 2} more, {MORE}" if len(said) > 2 else ""
        out.append(("RED: " if mine["red"] else "Also: ") + " · ".join(said[:2]) + more)
    return state, out


def _news(m: Row, seen: Row, state: Row) -> str:
    """What is different from the last turn, in one breath."""
    old, new = seen["next"], state["next"]
    went = f"{old} went to {to}, " if (to := m["went"].get(old)) else ""
    said = [f"{went}next free is now {new}"] if old != new else []
    said += [
        f"{n} now follows yours"
        for n in state["after"]
        if n not in seen.get("after", [])
    ]
    said += [f"the line is at {state['ends']}"] if seen["ends"] != state["ends"] else []
    done = len({*seen.get("red", [])} - {*state["red"]})
    return " · ".join(said + ([f"{done} red solved or changed"] if done else []))


def forget(state: Path, folder: Path, me: Collection[str]) -> None:
    """A session that starts, or that lost its context, has not seen anything yet."""
    for _, git in checkouts(folder):
        if (file := store(state, git)).is_file():
            with writing(state, file, 0.1) as db:
                # harness: allow-loop-io the few repositories of one workspace, each with a store of its own
                db.execute(
                    "DELETE FROM kept WHERE name = ?", ("seen:" + min(me, default=""),)
                )


def brief(state: Path, folder: Path, me: Collection[str]) -> list[str] | None:
    """The same lines for whoever asks for them, from what is kept. None if nobody has read a map here."""
    found = [_told(state, at, git)[0] for at, git in checkouts(folder)]
    said = [_tell(m, me, None, time.time())[1] for parts in found for m in parts or ()]
    known = any(parts is not None for parts in found)
    return [line for lines in said for line in lines][:3] if known else None


def at_event(event: str, payload: Mapping[str, Any], state: Path) -> str:
    """For a hook. Whatever goes wrong or takes long here, the turn goes on without this text."""
    begins = event == "SessionStart"
    first = event == "PreInvocation" and payload.get("invocationNum") == 0
    folder = payload.get("cwd")
    if (
        not (begins or first or event == "UserPromptSubmit")
        or not isinstance(folder, str)
        or not folder
    ):
        return ""
    import signal
    import sys

    from harness_core.actor import actor_ids, current_actor

    def late(*_: object) -> None:
        raise TimeoutError

    before = signal.signal(signal.SIGALRM, late)
    signal.setitimer(signal.ITIMER_REAL, LIMIT_S)
    try:
        session = payload.get("conversationId") or payload.get("session_id")
        me = actor_ids(current_actor(session_id=session))
        if begins:
            forget(state, Path(folder), me)
        return "" if begins else turn(state, Path(folder), me, time.time())
    except Exception as exc:
        print(f"Migrations not shown ({type(exc).__name__}).", file=sys.stderr)
        return ""
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)
