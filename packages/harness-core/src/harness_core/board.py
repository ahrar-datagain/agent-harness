"""The board: which pieces of work there are, in words for people, and how far each of them is.

Nobody keeps it. It is worked out each time from what is said anyway: the lines on a lead's desk, the verdicts of the readers,
the list of pieces that goes into each version, and the commit that is out. So nothing old stays on it, and nobody has to close
anything. What isn't known is never guessed.

A piece is shown once somebody has said in one sentence for people what it is. All others are only counted. Nothing else that
agents write gets here: no line of a desk, no title, branch or file. `board_page` draws it and `board_send` publishes it."""

import os
import re
import sqlite3
import tomllib
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from contextlib import suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from zoneinfo import ZoneInfo

from harness_core import desk, files, migration_view, neighbours, paths, threads
from harness_core.desk import No, World
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.threads import Address

BUILT: Final = "built"
RESTS: Final = "rests"
WAITS: Final = "waits"
BEING_READ: Final = "being-read"
BACK: Final = "back"
READ: Final = "read"
CHECK: Final = "check"
RED: Final = "red"
GREEN: Final = "green"
OUT: Final = "out"
WAY: Final = (OUT, GREEN, RED, CHECK, READ, BACK, BEING_READ, WAITS, RESTS, BUILT)
"""How far a piece can be, in the order in which people read it: first what they have, then what comes next."""

SENDER: Final = "harness:board"
"""The board itself, where it has something to say to the lead. It is no thread and no piece."""
UNIT: Final = "The board"
NONE: Final = "none"
"""A check that has ended without a result."""
SHOWN_S: Final = 86_400
"""So long a piece that is out stays on the board. After that it is counted."""
KEPT_S: Final = desk.KEPT_S
SILENT_S: Final = 40 * 60
"""A check in whose folder nothing has changed for so long, and that has no verdict, has ended without one. It can wait 20
minutes for room and then run one part of 10 minutes that writes nothing."""
AT_WORK_S: Final = 3 * 3600
"""A thread that has said nothing at the desk is named as being at work for so long after its last turn. That it is open says
nothing: one can lie there for weeks after its piece is out."""
WRITTEN_S: Final = 60
"""So long a verdict may take to be written. One that is there and says nothing yet is no missing one."""
AHEAD_S: Final = 300
"""So long before a quiet time nothing is begun any more."""
MOST: Final = 40
LIVE: Final = 8
"""So many of the newest checks are asked what is in them."""
PIECES: Final = 200
SHORT: Final = 12
SAID: Final = 160
NAME: Final = 60
_BIG: Final = 1 << 18
_ENDED: Final = "-stopped"

_DDL: Final = """
CREATE TABLE IF NOT EXISTS desk_people(
  thread TEXT NOT NULL, unit TEXT NOT NULL, text TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(thread, unit)
) STRICT, WITHOUT ROWID;
"""
"""A table of its own beside the lines. A session that still runs the older harness writes whole rows into theirs."""


# ---- What is set up on this machine -------------------------------------------------------------------------------------


class Settings(NamedTuple):
    """`board.toml` in the harness's configuration folder. Two machines can have a part of it: the one where the checks run
    only says `checks`, and the one that publishes says all the rest."""

    file: Path
    checks: Path | None
    address: str
    workspace: str
    lead: Address
    zone: ZoneInfo
    page: Path | None
    pieces: Path | None
    quiet: Path | None
    repo: Path | None
    out: str
    title: str


INSTALLED: Final = "installed"
_KEYS: Final = frozenset(
    "checks address workspace lead lead_at time_zone page pieces quiet repo out title".split()
)
_SLUG: Final = re.compile(r"(?=.{2,60}$)[a-z0-9]+(-[a-z0-9]+)*")


def _wrong(file: Path, what: str) -> No:
    """The reason comes first: another machine shows only the beginning, and a path can be long."""
    return No("board_settings_wrong", f"{what[:1].upper()}{what[1:]} It is about {file}.")  # fmt: skip


def settings(config: paths.HarnessPaths) -> Settings | None:
    """What is set up here, or nothing. What can't be understood is refused, or a board would be missing without a word."""
    file = config.config / "board.toml"
    try:
        said = tomllib.loads(file.read_bytes().decode())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise _wrong(file, f"It can't be read ({type(exc).__name__}).") from None
    if odd := sorted(said.keys() - _KEYS):
        raise _wrong(file, f"nobody knows {threads.one_line(', '.join(odd), 80)}.")
    if any(not isinstance(value, str) or not value.strip() for value in said.values()):
        raise _wrong(file, "every value is a text in quotes.")
    texts = cast(dict[str, str], said)

    def folder(name: str) -> Path | None:
        if name not in texts:
            return None
        found = Path(texts[name]).expanduser()
        if not found.is_absolute():
            raise _wrong(file, f"{name} begins with / or ~/.")
        return found

    address, lead = texts.get("address", ""), desk.NOBODY
    if address:
        if not _SLUG.fullmatch(address):
            raise _wrong(file, "address is the last part of the page's address: small letters, digits and hyphens.")  # fmt: skip
        if lacks := [name for name in ("workspace", "lead") if name not in texts]:
            raise _wrong(file, f"a page also needs {' and '.join(lacks)}.")
        lead = desk.address(texts.get("lead_at", "") or threads.machine(), texts["lead"])  # fmt: skip
    if "out" in texts and texts["out"].startswith("-"):
        raise _wrong(file, "out is a branch, or installed.")
    try:
        zone = ZoneInfo(texts.get("time_zone", "UTC"))
    except OSError, ValueError, KeyError:
        raise _wrong(file, "time_zone is a name such as Europe/Berlin.") from None
    return Settings(
        file=file,
        checks=folder("checks"),
        address=address,
        workspace=texts.get("workspace", ""),
        lead=lead,
        zone=zone,
        page=folder("page"),
        pieces=folder("pieces"),
        quiet=folder("quiet"),
        repo=folder("repo"),
        out=texts.get("out", INSTALLED),
        title=texts.get("title", "What is out, and what comes next"),
    )


class Quiet(NamedTuple):
    """No version goes out then. The board is silent as well, unless the list says that it goes on."""

    begin: float
    end: float
    goes_on: bool


def quiet(chosen: Settings) -> list[Quiet]:
    """The quiet times, the first one first: a line for each, `2026-12-26 00:30`, a tab, when it ends, a tab and what it is, for
    people. With `board` after one more tab only versions wait, and the board goes on. A line that nobody understands is
    refused: it may be the one that counts now."""
    if not chosen.quiet:
        return []
    found: list[Quiet] = []
    try:
        rows = chosen.quiet.read_text().splitlines()
    except (OSError, ValueError) as exc:
        raise _wrong(chosen.quiet, f"the quiet times can't be read ({type(exc).__name__}), so nothing goes out.") from None  # fmt: skip
    for n, row in enumerate(rows, 1):
        if not row.strip() or row.startswith("#"):
            continue
        first, last, *more = [*row.split("\t"), ""]
        try:
            begin, end = (
                datetime.strptime(text.strip(), "%Y-%m-%d %H:%M")
                .replace(tzinfo=chosen.zone)
                .timestamp()
                for text in (first, last)
            )
        except ValueError:
            raise _wrong(chosen.quiet, f"line {n} is no quiet time, so nothing goes out.") from None  # fmt: skip
        if end > begin:
            goes_on = len(more) > 1 and more[1].strip() == "board"
            found.append(Quiet(begin, end, goes_on))
    return sorted(found)


def is_quiet(times: Iterable[Quiet], now: float) -> float:
    """Until when it is quiet now, or 0. Two that touch are one."""
    until = 0.0
    for begin, end, _ in times:
        if begin - AHEAD_S <= max(now, until) and end > max(now, until):
            until = end
    return until


def silent(times: Iterable[Quiet]) -> list[Quiet]:
    """Those in which the board is silent too."""
    return [one for one in times if not one.goes_on]


class Known(NamedTuple):
    """A piece as the list of a person names it."""

    names: tuple[str, ...]
    name: str
    says: str


def _fold(name: str) -> str:
    return " ".join(name.casefold().split())


def described(chosen: Settings) -> list[Known]:
    """The list that somebody has begun by hand: `[[piece]]` with `unit`, one name or several, `name` and `says`. The names in
    `no_piece` stand in the lists of the versions and are nothing for people, such as a commit that only joins two others."""
    if not chosen.pieces:
        return []
    try:
        said = tomllib.loads(chosen.pieces.read_bytes().decode())
        return [
            Known(
                (
                    *map(
                        _fold,
                        [one["unit"]] if isinstance(one["unit"], str) else one["unit"],
                    ),
                ),  # fmt: skip
                desk.clean(one["name"], "the name", NAME),
                desk.clean(one["says"], "the sentence", SAID),
            )
            for one in said["piece"]
        ] + [Known((*map(_fold, said.get("no_piece", [])),), "", "")]
    except No as exc:
        raise _wrong(chosen.pieces, exc.said) from None
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
        raise _wrong(
            chosen.pieces, f"It can't be read ({type(exc).__name__})."
        ) from None


# ---- What this machine says ---------------------------------------------------------------------------------------------


def describe(state: Path, mine: Address, unit: str, text: str, now: float) -> None:
    """In one sentence for people what a piece is. It holds until somebody says another one, whatever line follows."""
    with desk.writing(state, also=_DDL) as db:
        row = mine[1], unit, text, now
        db.execute("INSERT OR REPLACE INTO desk_people VALUES(?, ?, ?, ?)", row)
        db.execute("DELETE FROM desk_people WHERE at < ?", (now - 6 * KEPT_S,))


def _said(state: Path) -> list[Row]:
    with migration_view.opened(desk.store(state)) as db:
        ask = "SELECT 1 FROM sqlite_schema WHERE name = 'desk_people'"
        if db is None or not db.execute(ask).fetchone():
            return []
        db.row_factory = sqlite3.Row
        ask = "SELECT * FROM desk_people ORDER BY at DESC LIMIT ?"
        return [dict(row) for row in db.execute(ask, (desk.MOST,))]


_COMMIT: Final = re.compile(r"[0-9a-f]{12,64}")
_WHOLE: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_VERDICT: Final = re.compile(r"(GREEN|RED) (\S+) ([0-9a-f]{12,64})\b")
_PASSED: Final = re.compile(r"\b(\d{1,9}) passed\b")


def pieces_of(text: str) -> tuple[str, list[list[str]], int]:
    """A list of pieces: the version's commit, then of each piece its name, its own commit and its last one in the version.
    And how many lines nobody understands.

    ```
    commit 40 letters
    NAME = OWN > IN IN IN
    ```
    Without `>` a piece went in as it was."""
    commit, rows, odd = "", list[list[str]](), 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        first, _, rest = line.partition(" ")
        if first == "commit" and _WHOLE.fullmatch(rest.strip()) and not commit:
            commit = rest.strip()
            continue
        name, equals, said = line.partition("=")
        own, moved, inside = said.partition(">")
        there = inside.split() if moved else own.split()
        fits = equals and name.strip() and _COMMIT.fullmatch(own.strip())
        if fits and there and all(map(_COMMIT.fullmatch, there)):
            rows.append(
                [threads.one_line(name, NAME), own.strip()[:SHORT], there[-1][:SHORT]]
            )
        else:
            odd += 1
    # What is too much is named like what nobody understands.
    return commit, rows[:PIECES], odd + max(0, len(rows) - PIECES)


def _text(at: Path) -> str:
    """What stands in a small file of ours, or nothing if there is none."""
    try:
        with at.open("rb") as file:
            return file.read(_BIG).decode(errors="replace")
    except FileNotFoundError:
        return ""


def _check(at: Path, now: float) -> Row | None:
    """One check: which version it is about, what is in it, and how it stands."""
    commit, rows, odd = pieces_of(_text(at / "pieces.txt"))
    if not commit:
        return None
    changed = {one.name: one.stat().st_mtime for one in os.scandir(at)}
    state, when, tests = NONE, changed.get("pieces.txt", now), 0
    hits = [_VERDICT.match(line) for line in _text(at / "verdict.txt").splitlines()]
    if last := [hit for hit in hits if hit]:
        if last[-1][2] == at.name and commit.startswith(last[-1][3]):
            state, when = last[-1][1].lower(), changed["verdict.txt"]
            passed = _PASSED.search(last[-1].string)
            tests = int(passed[1]) if passed else 0
    elif now - changed.get("verdict.txt", 0) < WRITTEN_S:
        state = CHECK
    elif "verdict.txt" not in changed and now - max(changed.values()) < SILENT_S:
        state = CHECK
    about = {"name": threads.one_line(at.name, NAME), "commit": commit, "state": state}
    return {**about, "at": when, "pieces": rows, "odd": odd, "tests": tests}


def checks(folder: Path, now: float) -> list[Row]:
    """The newest checks of this machine, each in a folder of its own with `pieces.txt` and, at its end, `verdict.txt`."""
    with os.scandir(folder) as there:
        found = [
            (one.stat(follow_symlinks=False).st_mtime, one.path)
            for one in there
            if one.is_dir(follow_symlinks=False) and not one.name.endswith(_ENDED)
        ]
    found = sorted((one for one in found if one[0] > now - KEPT_S), reverse=True)
    said, room = list[Row](), 2 * PIECES
    for _, path in found[:MOST]:
        # harness: allow-loop-io three small files of each of the newest checks, of which `MOST` count
        if one := _check(Path(path), now):
            # All of it goes to every machine, so there is an end to it. The newest check always goes along.
            if said and (room := room - len(one["pieces"])) < 0:
                break
            said.append(one)
    return said


def note(config: paths.HarnessPaths, chosen: Settings) -> Path:
    """Where `board_send` notes what it has sent, and of what nobody has said what it is."""
    return config.state / "board" / f"{chosen.address}.json"


def everywhere(config: paths.HarnessPaths, now: float) -> Row:
    """What this machine tells the others: what its pieces are for people, how its checks stand, and which desk it shows. What
    is wrong with its settings takes nothing else away, and whoever publishes reads it."""
    found: Row = {"said": _said(config.state), "checks": [], "shows": [], "wrong": ""}
    try:
        chosen = settings(config)
        if chosen and chosen.checks:
            found["checks"] = checks(chosen.checks, now)
        if chosen and chosen.address:
            names = {name for one in described(chosen) for name in one.names}
            asks: Row = cast(Row, files.read_state(note(config, chosen))).get("asks", {})  # fmt: skip
            row = "\t".join(chosen.lead), sorted(names)[: desk.MOST]
            found["shows"] = [[*row, asks.get("units", []), asks.get("at", 0.0)]]
    except No as exc:
        found["wrong"] = threads.one_line(exc.said)
    except (OSError, HarnessError) as exc:
        found["wrong"] = f"its checks can't be read ({type(exc).__name__})"
    return found


class Forms(NamedTuple):
    """The simple forms of `neighbours_list`, which has the one door for all that other machines say."""

    id: Callable[[Any], str]
    time: Callable[[Any], float]
    text: Callable[[Any], str]
    addresses: Callable[[Any], str]
    those: Callable[[Any, Callable[[Any], Any]], list[Any]]


def plain(said: Any, form: Forms) -> Row:
    """What a machine says about the board, each in its own form."""
    id_, time_, text = form.id, form.time, form.text

    def described_(row: Row) -> Row:
        return {
            **{"thread": id_(row["thread"]), "unit": text(row["unit"])},
            **{"text": text(row["text"]), "at": time_(row["at"])},
        }

    def piece(row: Any) -> list[str]:
        name, own, inside = row
        if not _COMMIT.fullmatch(own) or not _COMMIT.fullmatch(inside):
            raise ValueError("no commit")
        return [text(name), own, inside]

    def check(row: Row) -> Row:
        if row["state"] not in (CHECK, RED, GREEN, NONE) or not _WHOLE.fullmatch(row["commit"]):  # fmt: skip
            raise ValueError("no such check")
        return {
            **{
                "name": text(row["name"]),
                "commit": row["commit"],
                "odd": int(row["odd"]),
                "tests": int(row["tests"]),
            },  # fmt: skip
            **{"state": str(row["state"]), "at": time_(row["at"])},
            "pieces": form.those(row["pieces"], piece)[:PIECES],
        }

    def shows(row: Any) -> list[Any]:
        lead, names, asks, at = row
        both = form.those(names, text), form.those(asks, text)
        return [form.addresses(lead), *both, time_(at)]

    each = {"said": described_, "checks": check, "shows": shows}
    found: Row = {name: form.those(said[name], one) for name, one in each.items()}
    return {**found, "wrong": text(said.get("wrong", ""))}


# ---- What is known all together -----------------------------------------------------------------------------------------


class Piece(NamedTuple):
    """`since` is when that began, or of a piece that is being built the last word about it. 0 if nobody knows."""

    unit: str
    name: str
    says: str
    state: str
    since: float
    round: int = 0
    found: int = 0
    tests: int = 0


class Board(NamedTuple):
    """`at` is when it was worked out. All from `bare` on is for whoever runs the command, and never for the page."""

    at: float
    pieces: list[Piece]
    # Pieces whose thread is at work and hasn't said how far it is.
    working: list[str]
    # How many pieces nobody has described, and how many went out before.
    more: int
    earlier: int
    # When the board will be silent, and until when versions wait right now.
    quiet: list[Quiet]
    held: float
    bare: list[str]
    # Units with one more part on its way of which nobody has said what is new.
    again: list[str]
    trouble: list[str]
    # When each version was first seen to be out, and what it was called then: the next piece gets words of its own.
    out: dict[str, list[Any]]


class _Check(NamedTuple):
    name: str
    commit: str
    state: str
    at: float
    tests: int
    inside: str


class _Far(NamedTuple):
    """How far a commit is. `inside` is what it is called in the version, if it is out."""

    state: str
    since: float
    round: int = 0
    found: int = 0
    tests: int = 0
    inside: str = ""


class _Row(NamedTuple):
    """One thing that is known of a piece. Two parts of one piece have the same key."""

    key: str
    piece: Piece
    # Whether a commit stands behind it, or only a word.
    handed: bool
    # When whoever builds it has said what it is, and when they said anything last.
    described: float = 0
    word: float = 0
    # It is out, and one more part of it is on its way of which nobody has said what is new.
    again: bool = False


def _parts(state: Path, config: paths.HarnessPaths, world: World, now: float) -> list[tuple[str, float, Row]]:  # fmt: skip
    """What each machine has said about the board, with the difference of its clock. This one is asked right now."""
    others = [(one, *said) for one, said in world.boards.items() if one != world.here]
    return [*others, (world.here, 0.0, everywhere(config, now))]


def nice(unit: str) -> str:
    """The name of a unit as people write it. Whoever writes all of it in capitals means none of them, and the lists of the
    versions have small letters only."""
    if unit == unit.upper():
        words = [word if any(map(str.isdigit, word)) else word.lower() for word in unit.split()]  # fmt: skip
        unit = " ".join(words)
    return unit[:1].upper() + unit[1:] if unit[:1].islower() and unit.lower() == unit else unit  # fmt: skip


def _installed(chosen: Settings, config: paths.HarnessPaths) -> tuple[str, float, Path]:
    """The commit that is out, since when if that is known, and the repository that has it."""
    from harness_core import calm_git, installation

    repo = chosen.repo
    if repo is None:
        raise No("board_no_repo", f"{chosen.file} doesn't say which `repo` the versions are of, so nobody can say what is out.")  # fmt: skip
    if chosen.out != INSTALLED:
        ask = "rev-parse", "--verify", "--quiet", "--end-of-options", f"{chosen.out}^{{commit}}"  # fmt: skip
        return calm_git.look(repo, *ask).decode().strip(), 0.0, repo
    found = installation.installed(config)
    if not found.revision or not found.prefix:
        raise No("board_no_version", f"Which version is installed here can't be read ({found.reason}).")  # fmt: skip
    return found.revision, (found.prefix / "release.json").stat().st_mtime, repo


def _line(chosen: Settings, config: paths.HarnessPaths) -> tuple[str, float, set[str]]:
    """The commit that is out, and all that are in it."""
    from harness_core import calm_git

    commit, since, repo = _installed(chosen, config)
    return commit, since, {*calm_git.look(repo, "rev-list", commit).decode().split()}


def _inside(chosen: Settings, commit: str, out: str) -> set[str]:
    """What is in a version and not out yet. Nothing, if this machine doesn't have the commit: then its list has to do."""
    from harness_core import calm_git

    if not chosen.repo or not out:
        return set()
    try:
        said = calm_git.look(chosen.repo, "rev-list", commit, f"^{out}")
    except HarnessError, OSError:
        return set()
    return {one[:SHORT] for one in said.decode().split()}


class _Out:
    """Which commits are out. All go by their first twelve letters here."""

    def __init__(
        self, chosen: Settings, config: paths.HarnessPaths, wanted: Collection[str]
    ) -> None:
        self.trouble, self.commit, self.since, self.has = "", "", 0.0, set[str]()
        try:
            self.commit, self.since, line = _line(chosen, config)
            self.has = {one[:SHORT] for one in line} & {*wanted}
        except No as exc:
            self.trouble = exc.said
        except (HarnessError, OSError, ValueError) as exc:
            name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
            self.trouble = f"What is out can't be read right now ({name}), so no piece is shown as out."  # fmt: skip


class _All:
    """One look at everything, for one board."""

    def __init__(self, config: paths.HarnessPaths, chosen: Settings, out: Mapping[str, list[Any]], now: float) -> None:  # fmt: skip
        from harness_core import readings

        self.chosen, self.now, state = chosen, now, config.state
        self.world = world = desk.world(state, threads.machine())
        self.lead = world.now(chosen.lead)
        self.trouble = [world.trouble] if world.trouble else []
        self.lines = self._newest()
        self.mine = {world.now(line.sender) for line in self.lines}
        self.mine |= {who for who, lead_ in world.led.items() if world.now(lead_) == self.lead}  # fmt: skip
        tips = {line.tip for line in self.lines if line.ready and line.tip}
        self.reads = readings.known(state, world, now, tips)
        self.known = {name: one for one in described(chosen) for name in one.names}  # fmt: skip
        self.said: dict[tuple[Address, str], tuple[float, str]] = {}
        self.checks: dict[str, list[_Check]] = {}
        self.names: dict[str, str] = {}
        for machine, shift, said in _parts(state, config, world, now):
            self._add(machine, shift, said)
        wanted = {one.inside for some in self.checks.values() for one in some}
        self.line = _Out(chosen, config, wanted | {tip[:SHORT] for tip in tips})
        self.holds = self._holds()
        self.trouble += [self.line.trouble] if self.line.trouble else []
        self.before = bool(out)
        new = {one: [self._since(one), "", ""] for one in self.line.has - out.keys()}
        self.first: dict[str, list[Any]] = {**new, **{one: [*was] for one, was in out.items()}}  # fmt: skip

    def _newest(self) -> list[desk.Line]:
        """Of each unit on this desk what was said last, also if the lead has dealt with it."""
        newest: dict[tuple[Address, str], desk.Line] = {}
        for line in sorted(self.world.lines, key=lambda one: one.when):
            if line.sender[1] != SENDER and self.world.now(line.lead) == self.lead:
                newest[self.world.now(line.sender), line.unit] = line
        return [*newest.values()]

    def _add(self, machine: str, shift: float, said: Row) -> None:
        if said.get("wrong"):
            self.trouble.append(f"One of your machines says: {said['wrong']}")
        for row in said.get("said", ()):
            who, when = self.world.now((machine, row["thread"])), row["at"] + shift
            # Units of two projects can have one name, so only the words of this lead's own agents count.
            if who not in self.mine:
                continue
            # Whoever goes on with a unit in another thread has the same sentence. The newest one counts.
            for key in ((who, row["unit"]), (desk.NOBODY, _fold(row["unit"]))):
                if self.said.get(key, (0.0, ""))[0] < when:
                    self.said[key] = when, row["text"]
        for row in said.get("checks", ()):
            if row.get("odd"):
                self.trouble.append(f"{row['odd']} lines in the list of {row['name']} can't be understood, so those pieces aren't there.")  # fmt: skip
            for name, own, inside in row["pieces"]:
                about = row["name"], row["commit"], row["state"], row["at"] + shift, row["tests"]  # fmt: skip
                self.checks.setdefault(own, []).append(_Check(*about, inside))
                self.names[own] = name

    def _holds(self) -> list[tuple[_Check, set[str]]]:
        """The newest checks and what is in each of them, the newest first. A list only names what is new against the version
        before it, and Git knows all of it."""
        its, listed = dict[str, _Check](), dict[str, set[str]]()
        for one in [one for some in self.checks.values() for one in some]:
            listed.setdefault(one.commit, set()).add(one.inside)
            if one.state != NONE and (one.commit not in its or its[one.commit].at < one.at):  # fmt: skip
                its[one.commit] = one
        live = sorted(its.values(), key=lambda one: -one.at)[:LIVE]
        out = self.line.commit
        # harness: allow-loop-io one question for each of the newest checks, of which `LIVE` count
        return [(one, listed[one.commit] | _inside(self.chosen, one.commit, out)) for one in live]  # fmt: skip

    def _since(self, commit: str) -> float:
        """When it went out, as well as anybody can say: when this very version was installed, or now, if the last look didn't
        have it yet. On the first look of all, when its check was green."""
        its = [one for some in self.checks.values() for one in some if one.inside == commit]  # fmt: skip
        if any(one.commit == self.line.commit for one in its) and self.line.since:
            return self.line.since
        if self.before:
            return self.now
        return max((one.at for one in its if one.state == GREEN), default=0.0)

    def words(self, who: Address, unit: str, until: float = 0) -> tuple[str, str, float]:  # fmt: skip
        """What people call it, what it is, and when somebody has said that at the desk. What was said there is newer than the
        list. `until` leaves out what was said later: then it was about the next piece."""
        one = self.known.get(_fold(unit))
        name, says = (one.name, one.says) if one else (nice(unit), "")
        at, said = self.said.get((who, unit)) or self.said.get((desk.NOBODY, _fold(unit)), (0.0, ""))  # fmt: skip
        if said and not (until and says and at > until):
            return name, said, at
        return name, says, 0.0

    def key(self, unit: str) -> str:
        """What two parts of one piece have in common."""
        one = self.known.get(_fold(unit))
        return _fold(one.name if one else unit)

    def far(self, tip: str, ready: float) -> _Far:
        """How far a commit is that was handed in."""
        short = tip[:SHORT]
        its = sorted(self.checks.get(short, ()), key=lambda one: one.at)
        gone = next((one.inside for one in its if one.inside in self.line.has), "")
        if gone := gone or (short if short in self.line.has else ""):
            return _Far(OUT, self.first[gone][0], inside=gone)
        mine = {short, *(one.inside for one in its)}
        if has := [one for one, has in self.holds if mine & has]:
            # What has passed can go out with that version, also while a newer one that has it too is still being checked.
            last = next((one for one in has if one.state == GREEN), has[0])
            return _Far(last.state, last.at, tests=last.tests)
        from harness_core import readings

        one, none = self._reading(tip)
        if one and one.state == readings.OPEN:
            return _Far(BEING_READ, one.began or one.when, one.round)
        if one and one.state == readings.FIX:
            return _Far(BACK, ready, one.round, len(one.found))
        # Whoever has put it into a version has let it go on, also if that check has ended without a result.
        if its or none or one and one.state == readings.GO:
            return _Far(READ, ready)
        return _Far(WAITS, ready)

    def _reading(self, tip: str) -> tuple[Any, bool]:
        """The reading of this commit, or of the unit with which the lead lets it be read. And whether nobody has to."""
        if one := self.reads.of(tip):
            return one, False
        unit = next((line.unit for line in self.lines if line.tip == tip), "")
        if not unit or not (plan := self.reads.plan(self.lead, unit)):
            return None, False
        now = self.world.now
        its = [one for one in self.reads.readings if one.unit == plan.joined and now(one.lead) == self.lead]  # fmt: skip
        both = max(its, key=lambda one: one.when, default=None) if plan.joined else None
        return both, not plan.target and not plan.joined

    def _last(self, own: str) -> float:
        return max(one.at for one in self.checks[own])

    def rests(self, who: Address) -> bool:
        """Whether its thread is certainly no longer open. A machine that says nothing proves nothing."""
        return who not in self.world.states and not self.world.machines.get(who[0], "?")

    def _row(self, who: Address, unit: str, far: _Far, handed: bool = True, word: float = 0) -> _Row:  # fmt: skip
        """What is out keeps the words that it had when it went out."""
        name, says, at = self.words(who, unit, far.since if far.state == OUT else 0)
        if far.state == OUT:
            was = self.first[far.inside]
            if not was[2]:
                was[1:] = [name, says]
            name, says = was[1], was[2]
        piece = Piece(unit, name, says, *far[:-1])
        return _Row(self.key(unit), piece, handed, at, word)

    def _from_lines(self) -> Generator[_Row]:
        """What somebody has said at the desk."""
        for line in self.lines:
            who, taken = self.world.now(line.sender), self.world.mark(line.key).over >= line.at  # fmt: skip
            if line.ready and line.tip:
                yield self._row(who, line.unit, self.far(line.tip, line.when), word=line.when)  # fmt: skip
                continue
            state = WAITS if line.ready else RESTS if self.rests(who) else BUILT
            # The lead has said that it is dealt with, and nobody goes on with it. Nothing is left to show.
            if not taken or state == BUILT:
                yield self._row(who, line.unit, _Far(state, line.when), line.ready, line.when)  # fmt: skip

    def _from_versions(self) -> Generator[_Row]:
        """What stands in a version. Of the same name only the newest commit is still on its way."""
        newest: dict[str, str] = {}
        for own, name in self.names.items():
            last = newest.get(_fold(name))
            if not last or self._last(last) < self._last(own):
                newest[_fold(name)] = own
        tips = {line.tip[:SHORT] for line in self.lines if line.ready}
        for own, name in self.names.items():
            far = self.far(own, 0.0) if own not in tips else None
            if far and (far.state == OUT or newest[_fold(name)] == own):
                yield self._row(desk.NOBODY, name, far)

    def rows(self) -> list[_Row]:
        """Of each piece what is out, and what is on its way. A part that only somebody works on is one more piece as soon as
        they have said what it is. Until then only what is out stands there, and they are asked."""
        groups: dict[str, list[_Row]] = {}
        for row in (*self._from_lines(), *self._from_versions()):
            groups.setdefault(row.key, []).append(row)
        # A person has said of these that they are nothing for people.
        groups.pop("", None)
        found: list[_Row] = []
        for its in groups.values():
            out = [row for row in its if row.piece.state == OUT]
            last = max(out, key=lambda row: row.piece.since, default=None)
            if last:
                found.append(last)
            since = last.piece.since if last else 0.0
            # What was said before it went out was about what is out.
            rest = [row for row in its if row.piece.state != OUT and (row.handed or row.word > since)]  # fmt: skip
            if rest:
                # What was handed in says more than a word, what people get next more than all else, and what is newer more than
                # what is older.
                row = max(rest, key=lambda row: (row.handed, row.piece.state == GREEN, row.piece.since))  # fmt: skip
                there = last and self.now - since <= SHOWN_S and last.piece.says
                if last and not row.handed and row.described <= since:
                    row = row._replace(piece=row.piece._replace(says=""))
                elif there and row.piece.says in ("", there):
                    # The same words stand under what is out. What is new in this part, nobody has said yet.
                    row = row._replace(piece=row.piece._replace(says=""), again=True)
                found.append(row)
        return found

    def working(self, seen: Collection[str]) -> list[str]:
        """Pieces of which nobody has said how far they are, and whose thread is at work or was a short while ago."""
        found: set[str] = set()
        for who, (title, worked) in self.world.titles.items():
            unit, works = desk.unit_of(title), self.world.states[who] in desk.WORKS
            if who in self.mine and (works or self.now - worked <= AT_WORK_S):
                name, says, _ = self.words(who, unit)
                if says and self.key(unit) not in seen:
                    found.add(name)
        return sorted(found)


def look(config: paths.HarnessPaths, chosen: Settings, out: Mapping[str, list[Any]], now: float) -> Board:  # fmt: skip
    """The whole board as it stands now. `out` is what the last one has noted of versions that are out."""
    if not threads.machine():
        raise No("board_no_t3", "The board is made of what the threads of T3 say, and there is no T3 here.")  # fmt: skip
    every = _All(config, chosen, out, now)
    rows = every.rows()
    old = [row for row in rows if row.piece.state == OUT and now - row.piece.since > SHOWN_S]  # fmt: skip
    fresh = [row for row in rows if row not in old]
    pieces = [row.piece for row in fresh if row.piece.says or row.again]
    # Those that have moved last come first. The names decide between two of one moment, so that nothing jumps about.
    pieces.sort(key=lambda one: (WAY.index(one.state), -one.since, one.name))
    bare = sorted({row.piece.unit for row in fresh if not row.piece.says and not row.again})  # fmt: skip
    times = quiet(chosen)
    return Board(
        at=now,
        pieces=pieces,
        working=every.working({row.key for row in rows}),
        more=len(bare),
        earlier=len(old),
        quiet=[one for one in silent(times) if one.end > now],
        held=is_quiet(times, now),
        bare=bare,
        again=sorted({row.piece.unit for row in fresh if row.again}),
        trouble=every.trouble,
        # What is no longer in any list and on no desk is forgotten.
        out={**out}
        if every.line.trouble
        else {one: every.first[one] for one in sorted(every.line.has)},  # fmt: skip
    )


def wanted(world: World, lead: Address, unit: str, mine: Address, state: Path) -> str:
    """For whoever has said a line about a piece that a board shows, and of which nobody has said what it is."""
    lead = world.now(lead)
    boards: list[tuple[list[str], list[str], float]] = []
    for shift, part in world.boards.values():
        for whose, names, asks, at in part.get("shows", ()):
            if world.now(neighbours.address(whose)) == lead:
                boards.append((names, [_fold(one) for one in asks], at + shift))
    said = 0.0
    with suppress(sqlite3.Error, OSError, HarnessError):
        its = [row["at"] for row in _said(state) if (row["thread"], row["unit"]) == (mine[1], unit)]  # fmt: skip
        said = max(its, default=0.0)
    for names, asks, at in boards:
        # What was said in the last minutes, the board can't know yet.
        if _fold(unit) in asks and said < at - NEW_S:
            return f"Of {unit} people only see a number on your lead's board, or what went out before. {_ASK}"
        if not said and _fold(unit) not in names:
            return f"Your lead has a board for people, and {unit} is only a number there. {_ASK}"  # fmt: skip
    return ""


NEW_S: Final = 180
_ASK: Final = 'Say once in plain words what it is good for: `harness desk say --people "..."`, with `--unit NAME` if it is a new piece. No names of clients, no inner words.'  # fmt: skip


def fits(text: str) -> str:
    """A sentence for people, checked by what this machine knows of private names. The machine that publishes looks again."""
    from harness_core import leak

    said = desk.clean(text, "the sentence for people", SAID)
    scan: Callable[[str], Any] = partial(leak.scan_text, leak.Ruleset.local(leak.Denylist.load_optional(paths.resolve().leak_denylist)))  # fmt: skip
    if scan(said).hits:
        raise No("board_private", "This sentence has a private name or a key in it, and people see it on a page. Say it without that.")  # fmt: skip
    return said
