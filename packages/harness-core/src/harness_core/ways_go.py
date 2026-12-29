"""One machine goes the main ways of a program, on the old and on the new version, and says for each way how it came out (`ways`).

It is the same program here and on another machine. There it runs inside of one place that holds all of it, gets both versions and what
to do as one tree (`ways_away`), and compares by itself. Only changed pictures and the verdict travel back unless somebody asks for the rest."""

import json
import math
import os
import pwd
import re
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from hashlib import sha256
from heapq import nlargest
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, NamedTuple

from harness_core import content, paths, processes
from harness_core.errors import HarnessError
from harness_core.room import WHY, Room
from harness_core.run_service import (  # fmt: skip
    GIB,
    Ask,
    Outcome,
    Purpose,
    Size,
    Step,
    Stop,
    Work,
)
from harness_core.ways_compare import Difference, Files, compare, picture
from harness_core.ways_read import LARGEST, NO_PROGRAM, Blob

START, BUILD = "start", "build"

SAME, ASKED, UNASKED = "same", "different, as asked", "different, nobody asked for it"
FAILS, FAILED, WORKS = "fails now, didn't before", "failed before too", "works now, failed before"  # fmt: skip
NEW, NOT_GONE = "new, nothing to compare it with yet", "could not be gone"

_SLOWER, _SLOWER_S = 1.5, 1.0
"""More than half as long again, and more than a second longer."""
TIME: Final = "the time it takes"
_LAST_S: Final = 15
"""So long whoever is to end may take for it. The program that goes the ways gives each of its own ten seconds."""

_COMMIT: Final = re.compile(r"\b[0-9a-f]{7,40}\b")
_WORKER: Final = Path(__file__).with_name("_ways_worker.py")

_GIVEN: Final = re.compile(r"PATH|LANG|LANGUAGE|LC_\w+|TZ|USER|LOGNAME|SHELL|SSL_CERT_\w+|\w+_(?:proxy|PROXY)")  # fmt: skip
"""All that a run gets of this environment. The rest could be a key, or lead to a live system."""
_KEPT: Final = {
    "UV_CACHE_DIR": ".cache/uv",
    "UV_PYTHON_INSTALL_DIR": ".local/share/uv/python",
    "PIP_CACHE_DIR": ".cache/pip",
    "npm_config_cache": ".npm",
    "npm_config_store_dir": ".local/share/pnpm/store",
    "COREPACK_HOME": ".cache/node/corepack",
    "PLAYWRIGHT_BROWSERS_PATH": ".cache/ms-playwright",
    "GOMODCACHE": "go/pkg/mod",
    "CARGO_HOME": ".cargo",
    "RUSTUP_HOME": ".rustup",
}
"""What was downloaded once and is the same for everybody. With an empty home each run would fetch it again."""
_PROGRAMS: Final = (".cargo/bin", "go/bin")
"""Where some languages put their own programs. They are asked last, so nothing that is found without them becomes another one."""


class Plan(NamedTuple):
    """What a version says about its ways."""

    ways: dict[str, str]
    start: str = ""
    build: str = ""
    cores: int = 2
    memory_gb: float = 4
    limit_s: int = 600
    needs: Sequence[str] = ()
    """What a machine has to say in its `[room] can`, or nobody goes there."""
    wait_s: float = math.inf
    """So long they wait for room. After that they go without it. A project that doesn't say it never goes without room."""
    pictures: Sequence[str] = ()


@dataclass
class Way:
    name: str
    state: str
    said: str = ""
    """The shortest that says it: the wish, the difference or the last words of what failed."""
    differences: list[Difference] = field(default_factory=list[Difference])
    verdicts: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    """For each of them whether somebody wanted it, and the words that say so or why not."""
    notes: list[str] = field(default_factory=list[str])
    """What a person should know besides: what came only once, what can't be compared."""
    seconds: tuple[float, float] = (0, 0)
    alone: str = ""
    """It fails or differs on one machine only. That stops nothing, and somebody should know it."""

    @property
    def stuck(self) -> bool:
        """The machine can be to blame: it has no such program, no such database, or no way out. Another one may say something else."""
        return self.state in (FAILS, FAILED, WORKS, NOT_GONE) or any(NO_PROGRAM in one for one in self.notes)  # fmt: skip


@dataclass
class Task:
    """What is to be gone: the two versions as they lie in one folder, what each says of its ways, and which of them."""

    plans: dict[str, Plan]
    commits: tuple[str, str]
    names: list[str]


class Gone(NamedTuple):
    ways: list[Way]
    trips: _Trips | None
    """Every copy that went, the old ones first. None if a version couldn't even be built."""


def environment(home: Path) -> dict[str, str]:
    """A service has none of a person's own programs in its path, and neither has a run on another machine."""
    env = {k: v for k, v in os.environ.items() if _GIVEN.fullmatch(k)}
    given = (env.get("PATH") or os.defpath).split(":")
    rest = (*(str(home / one) for one in _PROGRAMS), "/opt/homebrew/bin", "/usr/local/bin")  # fmt: skip
    env["PATH"] = ":".join(dict.fromkeys((str(home / ".local/bin"), *given, *rest)))
    kept = {k: os.environ.get(k) or str(home / v) for k, v in _KEPT.items()}
    return env | {k: v for k, v in kept.items() if Path(v).is_dir()}


def unpack(packed: Path, to: Path) -> None:
    """The files of a version, outside of every checkout."""
    to.mkdir(mode=0o700, parents=True)
    with tarfile.open(packed) as archive:
        archive.extractall(to, filter="tar")
    packed.unlink()


@dataclass
class _Trip:
    """All ways once, on one copy of one version."""

    folder: Path
    source: Path
    commits: tuple[str, str]
    why: str = ""
    port: int = 0
    ways: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])

    def plain(self, text: str) -> str:
        """What the harness itself has made different: the folders, the port and the commit."""
        for path, name in self.names():
            text = text.replace(path, name)
        if self.port:
            text = re.sub(rf"(?<!\d){self.port}(?!\d)", "$PORT", text)
        return _COMMIT.sub(lambda x: "$COMMIT" if any(commit.startswith(x[0]) for commit in self.commits) else x[0], text)  # fmt: skip

    def names(self) -> list[tuple[str, str]]:
        """Some programs make one name out of a whole path."""
        own = str(self.folder)
        return [
            (f"http://127.0.0.1:{self.port}", "$AT"),
            *(
                (f"{own}/{name.lower()}", f"${name}")
                for name in ("HOME", "DATA", "TMPDIR")
            ),  # fmt: skip
            *(
                (f"{own}/own/{way}/{name.lower()}", f"${name}")
                for way in self.ways
                for name in ("HOME", "DATA", "TMPDIR")
            ),  # fmt: skip
            *((f"{own}/out/{way}", "$OUT") for way in self.ways),
            (own, "$RUN"),
            (re.sub(r"[^A-Za-z0-9]", "-", own), "$RUN"),
            (str(self.source), "$SOURCE"),
        ]

    def out(self, way: str) -> Files:
        root = self.folder / "out" / way
        return {
            str(file.relative_to(root)): _data(file)
            for file in sorted(root.rglob("*"))
            if not file.is_relative_to(root / "pictures")
            and (file.is_symlink() or not file.is_dir())
        }

    def end(self, way: str) -> str:
        """The last words of a way that failed."""
        done = self.ways.get(way)
        if not done:
            return self.why
        how = f"it took longer than {done['seconds']:.0f} s" if done["late"] else f"it ended with {done['code']}"  # fmt: skip
        return f"{how}: {self.last(way)}".removesuffix(": ")

    def last(self, log: str) -> str:
        with suppress(OSError):
            with (self.folder / "log" / log).open("rb") as file:
                file.seek(max(0, file.seek(0, os.SEEK_END) - 4000))
                text = self.plain(file.read().decode(errors="replace"))
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            return " / ".join(lines[-3:])[-300:]
        return ""


def _data(file: Path) -> bytes | Blob:
    if file.is_symlink():
        return f"link to {os.readlink(file)}".encode()
    if not file.is_file():
        return Blob("neither a file nor a folder", "")
    size = file.stat().st_size
    if size > LARGEST:
        with file.open("rb") as raw:
            mark = sha256()
            while part := raw.read(1 << 20):
                mark.update(part)
        return Blob(f"too large to be read ({size:,} bytes)", mark.hexdigest())
    return file.read_bytes()


WIDE: Final = 3
"""So many copies go at once where there is room for them: two old ones, so that noise is known, and one new one."""
_ALONE: Final = frozenset({"room_no_manager", "room_not_set", "room_run_inside_a_run", "room_group_unknown"})  # fmt: skip
"""Here nobody gives out places, or whoever started this holds one already."""


def size(plans: Mapping[str, Plan], wide: int = 1) -> Size:
    """What so many copies at once need."""
    cores = max(one.cores for one in plans.values())
    memory = max(one.memory_gb for one in plans.values())
    return Size(wide * cores, int(wide * memory * GIB), wide * GIB)


@dataclass
class Place:
    """Where the ways go: here, each copy at a place of its own, or inside of a place that somebody holds for all of it."""

    env: dict[str, str]
    stop: Stop
    wide: int
    """So many copies at once."""
    config: paths.HarnessPaths | None = None
    purpose: Purpose = "hand-in"
    wait: float = 3600
    waits: Callable[[str], None] = lambda _why: None
    """What it waits for as long as no copy goes, and nothing once one does."""
    going: set[int] = field(default_factory=set[int])
    """The threads whose copy goes right now."""
    patience: float = math.inf
    """So long they wait while none of them goes. After that they go without room, one after the other."""
    idle: float = field(default_factory=time.monotonic)
    """Since when none goes."""
    late: bool = False
    """Whether one has begun without room."""
    alone: threading.Lock = field(default_factory=threading.Lock)

    def run(self, argv: list[str], folder: Path, own: Path, wants: Plan, limit: float) -> str:  # fmt: skip
        """Run it where there is room, with a home in `own`, and why it has no end of its own if so."""
        places = {"HOME": own / "home", "TMPDIR": own / "tmp"}
        for one in places.values():
            one.mkdir(parents=True)
        env = self.env | {name: str(one) for name, one in places.items()}
        if not self.config:
            return self._alone(argv, folder, env, limit)
        step = Step("command", argv, folder, env)
        try:
            room = Room(self.config)
            asks, most = size({"": wants}), room.limits.size
            least = Size(min(asks.cores, most.cores), min(asks.memory, most.memory), min(asks.disk, most.disk))  # fmt: skip
            ask = Ask(Work(step, limit), folder, least, self.purpose, self.wait, "ways")
            done = self._asks(room, ask)
        except HarnessError as error:
            if error.code not in _ALONE:
                raise
            return self._alone(argv, folder, env, limit)
        finally:
            self.going.discard(threading.get_ident())
            self.idle = time.monotonic()
        if done.outcome == "finished":
            return "" if done.exit_code == 0 else f"it ended with {done.exit_code}"
        return f"{done.outcome} {done.reason}".strip().replace("_", " ")

    def _asks(self, room: Room, ask: Ask) -> Outcome:
        """With room, or once the patience has ended without it. Then the wait is only for memory, disk space and the copy before this one."""
        go = partial(room.run, stop=self.stop, tell=self._tell, begun=self._begun)
        left = 0.0 if self.late else self.idle + self.patience - time.monotonic()
        done = go(replace(ask, wait=max(0.0, min(ask.wait, left))))
        if done.outcome != "no_room" or self.patience == math.inf:
            return done
        with self.alone:
            while self.going and not self.stop.wait(0.2):
                pass
            self.late = True
            return go(replace(ask, anyway=True))

    def _tell(self, reason: str) -> None:
        if reason in WHY and not self.going:
            self.waits(WHY[reason])

    def _begun(self) -> None:
        self.going.add(threading.get_ident())
        self.waits("")

    def _alone(self, argv: list[str], folder: Path, env: dict[str, str], limit: float) -> str:  # fmt: skip
        """It ends with a word first, because a copy has a group of its own: nobody else would end it or let it put something
        away."""
        with subprocess.Popen(argv, cwd=folder, env=env, stdin=subprocess.DEVNULL, start_new_session=True) as child:  # fmt: skip
            until = time.monotonic() + limit
            try:
                while child.poll() is None:
                    if self.stop.wait(0.1):
                        return "cancelled"
                    if time.monotonic() > until:
                        return "timed out"
            finally:
                if child.poll() is None:
                    with suppress(OSError):
                        os.killpg(child.pid, signal.SIGINT)
                    with suppress(subprocess.TimeoutExpired):
                        child.wait(_LAST_S)
                processes.finish_group(child)
        return "" if child.returncode == 0 else f"it ended with {child.returncode}"

    def build(self, source: Path, wants: Plan) -> str:
        if not wants.build:
            return ""
        own = source.with_name(f"{source.name}-build")
        log = own / "log"
        call = f"({wants.build}\n) >{log} 2>&1"
        why = self.run(["/bin/sh", "-c", call], source, own, wants, wants.limit_s)
        if why:
            said = log.read_text(errors="replace").splitlines() if log.is_file() else []
            why = f"{why}: {' / '.join(one.strip() for one in said[-3:])[-300:]}"
        return why

    def go(self, trip: _Trip, wants: Plan, names: Sequence[str]) -> _Trip:
        trip.folder.mkdir()
        ways = [[name, wants.ways[name]] for name in names]
        job = {
            "folder": str(trip.folder),
            "source": str(trip.source),
            "start": wants.start,
            "ways": ways,
            "pictures": wants.pictures,
            "limit": wants.limit_s,
            "beside": wants.cores,
        }
        (trip.folder / "job.json").write_text(json.dumps(job))
        limit = (len(ways) + 1) * wants.limit_s + 60
        why = self.run([sys.executable, "-I", str(_WORKER), str(trip.folder / "job.json")], trip.folder, trip.folder / "worker", wants, limit)  # fmt: skip
        try:
            done = json.loads((trip.folder / "done.json").read_text())
        except OSError:
            trip.why = why or "it left nothing"
            return trip
        trip.why, trip.port, trip.ways = done["why"], done.get("port", 0), done["ways"]
        if trip.why:
            trip.why = f"{trip.why}: {trip.last(START)}".removesuffix(": ")
        return trip


type _Trips = tuple[list[_Trip], list[_Trip]]


def go(folder: Path, task: Task, place: Place, back: Path | None = None) -> Gone:
    """All ways on both versions, which lie in `folder` as `old` and `new`. What isn't there a second time was chance."""
    plans, commits, names = task.plans, task.commits, task.names
    before, after = plans["old"], plans["new"]
    with ThreadPoolExecutor(place.wide) as those:
        folders = [folder / one for one in plans]
        built = dict(zip(plans, those.map(place.build, folders, plans.values()), strict=True))  # fmt: skip
        if any(built.values()):
            which = "new" if built["new"] else "old"
            state = FAILS if which == "new" and not built["old"] else NOT_GONE
            said = f"the {which} version can't be built, {built[which]}"
            return Gone([Way(name, state, said) for name in names], None)
        count = iter(range(1, 9))

        def trips(asked: Mapping[str, int], what: Sequence[str]) -> _Trips:
            """What has a copy of its own goes all ways: a later one can rest on what an earlier one has done. Old and new go
            side by side, also where only two go at once, so both have the same machine at the same time."""
            todo = [
                (which, _Trip(folder / str(next(count)), folder / which, commits))
                for number in range(max(asked.values()))
                for which in plans
                if number < asked[which]
            ]

            def go(one: tuple[str, _Trip]) -> tuple[str, _Trip]:
                wants = plans[one[0]]
                ways = [x for x in wants.ways if x in what or (wants.start and x in names)]  # fmt: skip
                return one[0], place.go(one[1], wants, ways)

            done = list(those.map(go, todo))
            return [t for w, t in done if w == "old"], [t for w, t in done if w == "new"]  # fmt: skip

        olds, news = trips({"old": 2, "new": 1}, names)
        ways = [_look(name, before, after, olds, news, folder) for name in names]
        again = [way.name for way in ways if way.differences or way.state == FAILS]
        if again and not place.stop.is_set():
            more = trips({"old": 1, "new": 1}, again)
            olds, news = [*olds, *more[0]], [*news, *more[1]]
            ways = [_look(way.name, before, after, olds, news, folder) if way.name in again else way for way in ways]  # fmt: skip
    if ways and after.pictures:
        allowed = set(before.pictures) & set(after.pictures)
        _pictures(back or folder / "back", [w for w in ways if w.name in allowed], olds, news)  # fmt: skip
    return Gone(ways, (olds, news))


def _look(name: str, before: Plan, after: Plan, olds: list[_Trip], news: list[_Trip], folder: Path) -> Way:  # fmt: skip
    """How one way came out."""

    def well(trips: list[_Trip]) -> list[_Trip]:
        return [one for one in trips if one.ways.get(name, {}).get("code") == 0]

    olds = [one for one in olds if name in one.ways or one.why]
    news = [one for one in news if name in one.ways or one.why]
    broken = [one for one in news if one not in well(news)]
    if name not in before.ways:
        return Way(name, FAILS, broken[0].end(name)) if broken else Way(name, NEW)
    good, fine = well(olds), well(news)
    if not fine:
        if len(good) < len(olds):
            return Way(name, FAILED, broken[0].end(name))
        return Way(name, FAILS, broken[0].end(name))
    if not good:
        return Way(name, WORKS)
    way = Way(name, SAME)
    if broken:
        way.notes.append(f"failed once and then not again, {broken[0].end(name)}")
    if len(good) < 2:
        way.notes.append("failed once on the old version, so noise is not known")
    seen = compare(
        [one.out(name) for one in good],
        [one.out(name) for one in fine],
        [one.plain for one in (*good, *fine)],
    )
    way.differences = list(seen.differences)

    def elapsed(one: _Trip) -> float:
        seconds = float(one.ways[name]["seconds"])
        if name in after.pictures:
            timing = one.folder / "out" / name / "pictures" / "seconds"
            if timing.is_file(follow_symlinks=False):
                try:
                    spent = float(timing.read_text())
                    if 0 <= spent <= seconds + 0.01:
                        return round(max(0, seconds - spent), 2)
                except OSError, ValueError:
                    way.notes.append("could not read the time spent on pictures")
        return seconds

    took = max(map(elapsed, good)), min(map(elapsed, fine))
    way.seconds = took
    if took[1] > _SLOWER * took[0] and took[1] - took[0] > _SLOWER_S:
        way.differences.append(Difference(TIME, "", f"{took[0]:.1f} s", f"{took[1]:.1f} s"))  # fmt: skip
    if not seen.files and name not in after.pictures and not any(one.out(name) for one in fine):  # fmt: skip
        way.notes.append("leaves nothing in $OUT, so only its end was compared")
    way.notes += [f"nobody can say what is different in {one}" for one in seen.unread]
    way.notes += [f"{one} is something else each time, so little of it was compared" for one in seen.restless]  # fmt: skip
    if len(fine) > 1:
        way.notes += [f"once, and not a second time: {one.line()}" for one in seen.once[:2]]  # fmt: skip
    if way.differences and _other(before.ways[name], after.ways[name], folder):
        way.notes.append("the way itself is another one in the new version")
    return way


def _other(before: str, after: str, folder: Path) -> bool:
    """Whether the command or a file that it names has changed. The program itself may change: that is what this is for."""
    if before != after:
        return True
    for word in after.split():
        if "ways" not in Path(word).parts:
            continue
        a, b = folder / "old" / word, folder / "new" / word
        with suppress(OSError):
            if a.is_file() and b.is_file() and a.read_bytes() != b.read_bytes():
                return True
    return False


PAIRS = 12


def _pictures(back: Path, allowed: list[Way], olds: list[_Trip], news: list[_Trip]) -> None:  # fmt: skip
    """Compare inside the worker. Only the strongest changes make the journey home."""
    counts: dict[str, int] = {}

    def folders(way: str, trips: list[_Trip]) -> list[Path]:
        return [t.folder / "out" / way / "pictures" for t in trips if t.ways.get(way, {}).get("code") == 0]  # fmt: skip

    def names(d: Path) -> set[str]:
        if d.parent.is_symlink() or not d.is_dir(follow_symlinks=False):
            return set()
        return {p.name for p in d.glob("*.png") if p.is_file(follow_symlinks=False)}  # fmt: skip

    def changes() -> Iterable[dict[str, Any]]:
        for one in allowed:
            way = one.name
            good, fine = folders(way, olds), folders(way, news)
            if len(good) < 2 or not fine:
                continue
            dirs = good[0], good[1], fine[0]

            first, again, current = map(names, dirs)
            if not (first or again or current):
                one.notes.append("the way was asked for pictures but left none")
                continue
            common = first & again & current
            counts[way] = 0
            if missing := (first | again | current) - common:
                one.notes.append(f"steps without pictures on both sides: {len(missing)}")  # fmt: skip
            for name in common:
                old, repeat, new = (d / name for d in dirs)
                try:
                    if change := picture(old, repeat, new):
                        uses = new.with_suffix(".txt")
                        used = uses.read_text().splitlines() if uses.is_file(follow_symlinks=False) else []  # fmt: skip
                        counts[way] += 1
                        yield dict(change, way=way, name=new.stem, uses=used, source=(old, new))  # fmt: skip
                except (OSError, ValueError, struct.error, zlib.error) as exc:
                    one.notes.append(f"picture unreadable ({type(exc).__name__})")

    try:
        top = nlargest(PAIRS, changes(), key=rank)
        back.mkdir(exist_ok=True)
        for row in top:
            row["id"] = token_hex(12)
            for source, name in zip(row.pop("source"), picture_names(row), strict=True):
                shutil.copyfile(source, back / name)
        (back / "pictures.json").write_text(json.dumps(dict(items=top, counts=counts)))
    except OSError as exc:
        for one in allowed:
            one.notes.append(f"could not return pictures ({type(exc).__name__})")


def rank(row: dict[str, Any]) -> tuple[int, str, str]:
    return row["score"], row["way"], row["name"]


def picture_names(row: dict[str, Any]) -> tuple[str, str]:
    key = paths.safe_name(row["id"], what="picture")
    return f"{key}-before.png", f"{key}-now.png"


def _skip_pictures(folder: str, names: list[str]) -> list[str]:
    return ["pictures"] if Path(folder).parent.name == "out" else []


def keep(both: _Trips, to: Path) -> None:
    to.mkdir(parents=True)
    for which, trips in zip(("old", "new"), both, strict=True):
        for i, trip in enumerate(trips, 1):
            for part in ("out", "log"):
                if (trip.folder / part).is_dir():
                    shutil.copytree(trip.folder / part, to / f"{which}-{i}" / part, symlinks=True, ignore=_skip_pictures if part == "out" else None)  # fmt: skip


SAID, KEPT = "ways.json", "kept.tar"
OUT: Final = "HARNESS_OUT"


def longest(task: Task, wide: int) -> float:
    """So long all of it may take when every way takes as long as it may: the builds, three copies and then two more."""
    limit = max(one.limit_s for one in task.plans.values())
    rounds = sum(math.ceil(copies / wide) for copies in (3, 2))
    return math.ceil(2 / wide) * limit + rounds * ((len(task.names) + 1) * limit + 60)


def there(wide: int, kept: bool) -> int:
    """Whoever holds the place there calls this in the tree that has arrived. What it leaves goes back, and the kept folders as one file,
    because links don't travel. The ways go outside of this tree: it is a repository, and a program that asks Git where it is would find it.
    What was downloaded once lies in the real home of this machine, and not in the empty one of a run."""
    job = json.loads(Path("job.json").read_text())
    task = Task({name: Plan(*one) for name, one in job["plans"].items()}, (job["old"], job["new"]), job["names"])  # fmt: skip
    folder, back = Path(tempfile.mkdtemp(prefix="w")), Path(os.environ[OUT])
    for name in task.plans:
        packed = folder / f"{name}.tar"
        content.git(Path(), "archive", "--format=tar", f"--output={packed}", f"HEAD:{name}")  # fmt: skip
        unpack(packed, folder / name)
    env = environment(Path(pwd.getpwuid(os.getuid()).pw_dir))
    gone = go(folder, task, Place(env, Stop(), wide), back)
    if kept and gone.trips:
        keep(gone.trips, folder / "kept")
        with tarfile.open(back / KEPT, "w") as tar:
            tar.add(folder / "kept", "")
    (back / SAID).write_text(json.dumps([asdict(way) | {"differences": way.differences} for way in gone.ways]))  # fmt: skip
    return 0


def read(folder: Path) -> list[Way]:
    """What a run on another machine has brought back."""
    rows = json.loads((folder / SAID).read_text())
    ways = list[Way]()
    for row in rows:
        way = Way(**row)
        way.differences = [Difference(*one) for one in row["differences"]]
        way.verdicts = [(one[0], one[1]) for one in row["verdicts"]]
        way.seconds = row["seconds"][0], row["seconds"][1]
        ways.append(way)
    return ways
