"""The main ways of a program, gone on the old and on the new version: what is different, and had anybody asked for that?

A project names three to ten ways in `[ways]` of its `.harness.toml`, each one command that goes the whole way and leaves in `$OUT`
what came out. Nobody writes down what is right: the version that is live says it. It goes each way twice, and where it differs from
itself is noise (`ways_compare`). What else is different has to come a second time, in a second pair of runs. Only then a model gets
it, together with what was asked for, and says whether somebody wanted that. The words it rests on have to stand there letter by letter.

Each version lies in a clean folder of its own and gets an empty home, so nothing here reaches a checkout, a live system or what
another run has left. All of it is gone afterwards."""

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    ask,
    calm_git,
    colophon_tickets,
    content,
    files,
    inbox,
    paths,
    processes,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.room import Room
from harness_core.run_service import GIB, Ask, Size, Step, Stop, Work
from harness_core.ways_compare import EMPTY, Difference, Files, compare
from harness_core.ways_read import LARGEST, Blob

START, BUILD, ROOM = "start", "build", "room"
MOST: Final = 10
KEPT_S: Final = 90 * 86_400

SAME, ASKED, UNASKED = "same", "different, as asked", "different, nobody asked for it"
FAILS, FAILED, WORKS = "fails now, didn't before", "failed before too", "works now, failed before"  # fmt: skip
NEW, NOT_GONE = "new, nothing to compare it with yet", "could not be gone"
BAD: Final = frozenset({UNASKED, FAILS})

_NAME: Final = re.compile(r"[a-z0-9][a-z0-9_-]{0,40}")
_TIME: Final = re.compile(r"(\d+)\s*([smh])")
_COMMIT: Final = re.compile(r"\b[0-9a-f]{7,40}\b")
_TICKET: Final = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d+\b")
_FOUND_S: Final = 60
_WORKER: Final = Path(__file__).with_name("_ways_worker.py")

_SLOWER, _SLOWER_S = 1.5, 1.0
"""More than half as long again, and more than a second longer."""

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


class Plan(NamedTuple):
    """What a version says about its ways."""

    ways: dict[str, str]
    start: str = ""
    build: str = ""
    cores: int = 2
    memory_gb: float = 4
    limit_s: int = 600


@dataclass
class Way:
    name: str
    state: str
    # The shortest that says it: the wish, the difference or the last words of what failed.
    said: str = ""
    differences: list[Difference] = field(default_factory=list[Difference])
    # What a person should know besides: what came only once, what can't be compared.
    notes: list[str] = field(default_factory=list[str])
    seconds: tuple[float, float] = (0, 0)


@dataclass
class Result:
    old: str
    new: str
    live: str
    ways: list[Way] = field(default_factory=list[Way])
    # Why nothing was compared. Empty if it was.
    why: str = ""
    seconds: float = 0
    tokens: int = 0

    @property
    def good(self) -> bool:
        """Nothing in the way of going live. What nobody could go or compare is not good either."""
        return not self.why and all(one.state not in BAD and one.state != NOT_GONE for one in self.ways)  # fmt: skip


def _wrong(key: str, reason: str) -> HarnessError:
    return workspace_policy.invalid(".harness.toml", f"ways.{key}" if key else "ways", reason)  # fmt: skip


def plan(table: Mapping[str, Any]) -> Plan:
    ways: dict[str, str] = {}
    room: dict[str, Any] = {}
    for key, value in table.items():
        if key == ROOM and isinstance(value, dict):
            room = cast(dict[str, Any], value)
        elif not isinstance(value, str) or not value.strip():
            raise _wrong(key, "expected_command")
        elif key not in (START, BUILD):
            if not _NAME.fullmatch(key):
                raise _wrong(key, "expected_short_name")
            ways[key] = value
    if len(ways) > MOST:
        raise _wrong("", "more_than_ten")
    cores, memory, limit = room.get("cores", 2), room.get("memory", 4), room.get("limit", "10m")  # fmt: skip
    if set(room) - {"cores", "memory", "limit"} or type(cores) is not int or cores < 1 or not isinstance(memory, (int, float)) or memory <= 0:  # fmt: skip
        raise _wrong(ROOM, "expected_cores_memory_limit")
    if not (at := _TIME.fullmatch(str(limit))):
        raise _wrong(f"{ROOM}.limit", "expected_time")
    seconds = int(at[1]) * {"s": 1, "m": 60, "h": 3600}[at[2]]
    return Plan(ways, table.get(START, ""), table.get(BUILD, ""), cores, float(memory), seconds)  # fmt: skip


def named(root: Path) -> Plan:
    """The ways that this checkout names. A worktree can have others than the main checkout, which holds for all other settings."""
    with suppress(OSError, tomllib.TOMLDecodeError):
        if table := tomllib.loads((root / ".harness.toml").read_text()).get("ways"):
            return plan(table)
    return plan(workspace_policy.load_section(root, "ways"))


# --- which two versions ----------------------------------------------------------------------------------------------


def _commit(root: Path, name: str) -> str:
    if name.startswith("-"):
        return ""
    with suppress(HarnessError):
        said = calm_git.look(root, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")  # fmt: skip
        return said.decode().strip()
    return ""


def live(root: Path) -> tuple[str, str]:
    """The commit that is live, and how that is known. Where the project says how to see it, nothing else counts."""
    seen = workspace_policy.load_section(root, "live").get("seen")
    if seen:
        try:
            done = subprocess.run(
                ["/bin/sh", "-c", str(seen)],
                cwd=root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_FOUND_S,
                check=True,
            )
        except subprocess.SubprocessError, OSError:
            raise HarnessError("ways_live_not_seen") from None
        text = done.stdout.decode(errors="replace").strip()
        words = [text] if text and len(text.split()) == 1 else []
        for one in [*words, *_COMMIT.findall(text)]:
            if commit := _commit(root, one):
                return commit, "live"
        raise HarnessError("ways_live_unknown")
    for name in ("HEAD", "main", "master"):
        if commit := _commit(root, f"refs/remotes/origin/{name}"):
            return commit, "main line at origin"
    raise HarnessError("ways_no_old")


# --- what was asked for ----------------------------------------------------------------------------------------------


class Wish(NamedTuple):
    # What somebody asked for, in their words.
    words: str
    # The commits that only the new version has: which, and what they say.
    commits: list[tuple[str, str]]
    # The first lines of those that only the old one has.
    undone: list[str]
    # There are older commits whose words nobody has read.
    cut: bool = False

    def where(self, copy: str) -> str | None:
        """Where the copy stands. None if it stands nowhere."""
        if _plain(copy) in _plain(self.words):
            return ""
        return next((c[:9] for c, said in self.commits if _plain(copy) in _plain(said)), None)  # fmt: skip


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[`*_“”\"']", "", text).lower().split())


def _asked(root: Path, old: str, new: str, words: str) -> Wish:
    def log(since: str, to: str) -> list[tuple[str, str]]:
        raw = calm_git.look(root, "log", "--no-merges", f"--max-count={_COMMITS + 1}", "--format=%H%n%B%x00", f"{since}..{to}")  # fmt: skip
        rows = [one.strip().partition("\n") for one in raw.decode(errors="replace").split("\0")]  # fmt: skip
        return [(commit, _message(said)) for commit, _, said in rows if commit]

    commits = log(old, new)
    if not words:
        words = _tickets(root, "\n".join(said for _, said in commits))
    undone = [said.split("\n")[0] for _, said in log(new, old)]
    return Wish(words, commits[:_COMMITS], undone, len(commits) > _COMMITS)


def _message(said: str) -> str:
    return re.sub(r"(?im)^(co-authored-by|signed-off-by):.*$", "", said).strip()


def _tickets(root: Path, text: str) -> str:
    """The words of the tickets that the commits name, where this project has tickets."""
    out: list[str] = []
    with suppress(HarnessError, OSError, subprocess.SubprocessError):
        if not colophon_tickets.read_workspace_config(root):
            return ""
        for key in list(dict.fromkeys(_TICKET.findall(text)))[:5]:
            # harness: allow-loop-io at most five, and only what a commit names
            issue = colophon_tickets.view_issue(key) or {}
            said = [str(issue.get(part) or "") for part in ("title", "description")]
            out.append(f"{key}: {' '.join(said)[:1500]}")
    return "\n".join(out)


# --- the folders of a run --------------------------------------------------------------------------------------------


def _export(root: Path, commit: str, to: Path) -> None:
    """The files of a commit, outside of every checkout."""
    to.mkdir(mode=0o700)
    packed = to.with_suffix(".tar")
    env = calm_git.environment(root)
    repository.git(root, "archive", "--format=tar", f"--output={packed}", commit, env=env)  # fmt: skip
    with tarfile.open(packed) as archive:
        archive.extractall(to, filter="tar")
    packed.unlink()


def _remove(folder: Path) -> None:
    def again(act: Callable[[str], object], path: str, _error: BaseException) -> None:
        # Some programs leave folders that nobody may write to.
        with suppress(OSError):
            os.chmod(os.path.dirname(path), 0o700)
            os.chmod(path, 0o700)
            act(path)

    shutil.rmtree(folder, onexc=again)


class _Folder:
    """One folder for all of a run. Its lock says that somebody is at work in it: one without is left over, and goes."""

    def __init__(self, config: paths.HarnessPaths) -> None:
        self.all = files.ensure_private_dir(config.state / "ways" / "now", base=config.state)  # fmt: skip
        for old in self.all.iterdir():
            with suppress(HarnessError, OSError):
                if old.is_dir():
                    with files.exclusive_lock(self.all / f".{old.name}", timeout_s=0):
                        _remove(old)
                    self.unlock(old)
        self.path = self.all / token_hex(4)
        self.lock = self.all / f".{self.path.name}"

    def __enter__(self) -> Path:
        self.held = files.exclusive_lock(self.lock, timeout_s=5)
        self.held.__enter__()
        self.path.mkdir(mode=0o700)
        return self.path

    def __exit__(self, *_: object) -> None:
        with suppress(FileNotFoundError):
            _remove(self.path)
        self.held.__exit__(None, None, None)
        self.unlock(self.path)

    def unlock(self, folder: Path) -> None:
        for rest in self.all.glob(f".{folder.name}*"):
            rest.unlink(missing_ok=True)


def _environment() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if _GIVEN.fullmatch(k)}
    home = Path.home()
    kept = {k: os.environ.get(k) or str(home / v) for k, v in _KEPT.items()}
    return env | {k: v for k, v in kept.items() if Path(v).is_dir()}


# --- going the ways --------------------------------------------------------------------------------------------------


@dataclass
class _Trip:
    """All ways once, on one copy of one version."""

    folder: Path
    source: Path
    commit: str
    why: str = ""
    port: int = 0
    ways: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])

    def plain(self, text: str) -> str:
        """What the harness itself has made different: the folders, the port and the commit."""
        for path, name in self.names():
            text = text.replace(path, name)
        if self.port:
            text = re.sub(rf"(?<!\d){self.port}(?!\d)", "$PORT", text)
        return _COMMIT.sub(lambda x: "$COMMIT" if self.commit.startswith(x[0]) else x[0], text)  # fmt: skip

    def names(self) -> list[tuple[str, str]]:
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
            # Some programs make one name out of a whole path.
            (re.sub(r"[^A-Za-z0-9]", "-", own), "$RUN"),
            (str(self.source), "$SOURCE"),
        ]

    def out(self, way: str) -> Files:
        root = self.folder / "out" / way
        return {
            str(file.relative_to(root)): _data(file)
            for file in sorted(root.rglob("*"))
            if file.is_symlink() or not file.is_dir()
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


_ALONE: Final = frozenset({"room_no_manager", "room_not_set", "room_run_inside_a_run", "room_group_unknown"})  # fmt: skip
"""Here nobody gives out places, or whoever started this holds one already."""


@dataclass
class _Work:
    config: paths.HarnessPaths
    env: dict[str, str]
    stop: Stop

    def place(self, argv: list[str], folder: Path, own: Path, wants: Plan, limit: float) -> str:  # fmt: skip
        """Run it where there is room, with a home in `own`, and why it has no end of its own if so."""
        places = {"HOME": own / "home", "TMPDIR": own / "tmp"}
        for one in places.values():
            one.mkdir(parents=True)
        env = self.env | {name: str(one) for name, one in places.items()}
        step = Step("command", argv, folder, env)
        try:
            room = Room(self.config)
            most = room.limits.size
            size = Size(min(wants.cores, most.cores), min(int(wants.memory_gb * GIB), most.memory), min(GIB, most.disk))  # fmt: skip
            done = room.run(Ask(Work(step, limit), folder, size, "hand-in", 3600, "ways"), stop=self.stop)  # fmt: skip
        except HarnessError as error:
            if error.code not in _ALONE:
                raise
            return self._alone(argv, folder, env, limit)
        if done.outcome == "finished":
            return "" if done.exit_code == 0 else f"it ended with {done.exit_code}"
        return f"{done.outcome} {done.reason}".strip().replace("_", " ")

    def _alone(self, argv: list[str], folder: Path, env: dict[str, str], limit: float) -> str:  # fmt: skip
        with subprocess.Popen(argv, cwd=folder, env=env, stdin=subprocess.DEVNULL, start_new_session=True) as child:  # fmt: skip
            until = time.monotonic() + limit
            try:
                while child.poll() is None:
                    if self.stop.wait(0.1):
                        return "cancelled"
                    if time.monotonic() > until:
                        return "timed out"
            finally:
                processes.finish_group(child)
        return "" if child.returncode == 0 else f"it ended with {child.returncode}"

    def build(self, source: Path, wants: Plan) -> str:
        if not wants.build:
            return ""
        own = source.with_name(f"{source.name}-build")
        log = own / "log"
        call = f"({wants.build}\n) >{log} 2>&1"
        why = self.place(["/bin/sh", "-c", call], source, own, wants, wants.limit_s)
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
            "limit": wants.limit_s,
            "beside": wants.cores,
        }
        (trip.folder / "job.json").write_text(json.dumps(job))
        limit = (len(ways) + 1) * wants.limit_s + 60
        why = self.place([sys.executable, "-I", str(_WORKER), str(trip.folder / "job.json")], trip.folder, trip.folder / "worker", wants, limit)  # fmt: skip
        try:
            done = json.loads((trip.folder / "done.json").read_text())
        except OSError:
            trip.why = why or "it left nothing"
            return trip
        trip.why, trip.port, trip.ways = done["why"], done.get("port", 0), done["ways"]
        if trip.why:
            trip.why = f"{trip.why}: {trip.last(START)}".removesuffix(": ")
        return trip


# --- all of it -------------------------------------------------------------------------------------------------------


def run(
    root: Path,
    old: str = "",
    new: str = "HEAD",
    wish: str = "",
    *,
    only: Sequence[str] = (),
    keep: Path | None = None,
    stop: Stop | None = None,
) -> Result:
    """Whether what people do with this program is the same in `new` as in `old`, or whoever asked for `wish` wanted it otherwise.

    Without `old` it is what is live, and without `wish` the tickets that the commits name. `keep` is a new folder for what came
    out, for whoever wants to look."""
    began, config = time.monotonic(), paths.resolve()
    here, how = (_commit(root, old), "") if old else live(root)
    there = _commit(root, new)
    if not here or not there:
        raise HarnessError("ways_no_commit")
    result = Result(here, there, how)
    if here == there:
        result.why = "Both are the same commit, so there is nothing to compare."
        return result
    with _Folder(config) as folder:
        work = _Work(config, _environment(), stop or Stop())
        plans = {name: _version(root, commit, folder / name) for name, commit in (("old", here), ("new", there))}  # fmt: skip
        both = _both(folder, plans, (here, there), only, result, work)
        if keep and both:
            _keep(both, keep)
        wants = _asked(root, here, there, wish)
        result.tokens = _judge(result.ways, wants)
    result.seconds = round(time.monotonic() - began, 1)
    _note(config, root, result)
    return result


def _version(root: Path, commit: str, to: Path) -> Plan:
    _export(root, commit, to)
    try:
        table = tomllib.loads((to / ".harness.toml").read_text())
    except OSError, ValueError:
        table = {}
    if "ways" not in table:
        # The settings can also stand in the folder around several repositories, which has no versions.
        around, file = workspace_policy.section_with_source(root, "ways")
        if file and not (file.parent / ".git").exists():
            return plan(around)
    return plan(table.get("ways", {}))


type _Trips = tuple[list[_Trip], list[_Trip]]


def _both(
    folder: Path,
    plans: Mapping[str, Plan],
    commits: tuple[str, str],
    only: Sequence[str],
    result: Result,
    work: _Work,
) -> _Trips | None:
    before, after = plans["old"], plans["new"]
    names = [name for name in after.ways if not only or name in only]
    if unknown := set(only) - set(after.ways):
        result.why = f"The new version has no way called {', '.join(sorted(unknown))}."
        return None
    if not names:
        result.why = "The new version names no ways."
        return None
    wide = 3 if (os.cpu_count() or 1) >= 6 else 1
    with ThreadPoolExecutor(wide) as those:
        folders = [folder / one for one in plans]
        built = dict(zip(plans, those.map(work.build, folders, plans.values()), strict=True))  # fmt: skip
        if any(built.values()):
            which = "new" if built["new"] else "old"
            state = FAILS if which == "new" and not built["old"] else NOT_GONE
            said = f"the {which} version can't be built, {built[which]}"
            result.ways += [Way(name, state, said) for name in names]
            return None
        count = iter(range(1, 9))

        def trips(asked: Mapping[str, int], what: Sequence[str]) -> _Trips:
            """What has a copy of its own goes all ways: a later one can rest on what an earlier one has done."""
            todo = [
                (which, _Trip(folder / str(next(count)), folder / which, commit))
                for which, commit in zip(plans, commits, strict=True)
                for _ in range(asked[which])
            ]

            def go(one: tuple[str, _Trip]) -> tuple[str, _Trip]:
                wants = plans[one[0]]
                ways = [x for x in wants.ways if x in what or (wants.start and x in names)]  # fmt: skip
                return one[0], work.go(one[1], wants, ways)

            done = list(those.map(go, todo))
            return [t for w, t in done if w == "old"], [t for w, t in done if w == "new"]  # fmt: skip

        olds, news = trips({"old": 2, "new": 1}, names)
        ways = [_look(name, before, after, olds, news, folder) for name in names]
        again = [way.name for way in ways if way.differences or way.state == FAILS]
        if again and not work.stop.is_set():
            # What isn't there a second time was chance.
            more = trips({"old": 1, "new": 1}, again)
            olds, news = [*olds, *more[0]], [*news, *more[1]]
            ways = [_look(way.name, before, after, olds, news, folder) if way.name in again else way for way in ways]  # fmt: skip
    if work.stop.is_set():
        result.why = "Somebody ended it."
        return None
    result.ways += ways
    result.ways += [Way(name, SAME, "", notes=["is no way any more in the new version"]) for name in before.ways if name not in after.ways and not only]  # fmt: skip
    return olds, news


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
    took = max(one.ways[name]["seconds"] for one in good), min(one.ways[name]["seconds"] for one in fine)  # fmt: skip
    way.seconds = took
    if took[1] > _SLOWER * took[0] and took[1] - took[0] > _SLOWER_S:
        way.differences.append(Difference("the time it takes", "", f"{took[0]:.1f} s", f"{took[1]:.1f} s"))  # fmt: skip
    if not seen.files and not any(one.out(name) for one in fine):
        way.notes.append("leaves nothing in $OUT, so only its end was compared")
    way.notes += [f"nobody can say what is different in {one}" for one in seen.unread]
    if seen.ids:
        more = f", and {len(seen.ids) - 1} more ids" if len(seen.ids) > 1 else ""
        way.notes.append(f"only an id is another one: {seen.ids[0].line()}{more}")
    way.notes += [f"{one} is something else each time, so little of it was compared" for one in seen.restless]  # fmt: skip
    if len(fine) > 1:
        way.notes += [f"once, and not a second time: {one.line()}" for one in seen.once[:2]]  # fmt: skip
    if way.differences and _other(before.ways[name], after.ways[name], folder):
        way.notes.append("the way itself is another one in the new version")
    return way


def _other(before: str, after: str, folder: Path) -> bool:
    """Whether the command or a file that it names has changed."""
    if before != after:
        return True
    for word in after.split():
        if "ways" not in Path(word).parts:
            # The program itself may change, that is what this is for.
            continue
        a, b = folder / "old" / word, folder / "new" / word
        with suppress(OSError):
            if a.is_file() and b.is_file() and a.read_bytes() != b.read_bytes():
                return True
    return False


def _keep(both: _Trips, to: Path) -> None:
    to.mkdir(parents=True)
    for which, trips in zip(("old", "new"), both, strict=True):
        for i, trip in enumerate(trips, 1):
            for part in ("out", "log"):
                if (trip.folder / part).is_dir():
                    shutil.copytree(trip.folder / part, to / f"{which}-{i}" / part, symlinks=True)  # fmt: skip


# --- was it meant? ---------------------------------------------------------------------------------------------------


_MOST_ASKED: Final = 24
_TEXT: Final = 14_000
_COMMITS: Final = 600
_JUDGE_S: Final = 90
MEANT, NOT_MEANT, OPEN, VERSION = "meant", "not meant", "can't tell", "version"

QUESTION: Final = """\
Two versions of a program did the same thing, the way people use it every day. You get what is different in what came out, and the \
words of what was asked for: the wish, and what the commits between the two versions say about themselves.

For each difference say one of these:
meant: the words ask for exactly this, or it follows plainly from what they ask for. Copy letter by letter the words it rests on, at \
most 20 words. That a commit is about the same part of the program isn't enough.
not meant: the words say nothing of it or the opposite, and whoever uses the program would meet it. Something that is gone, empty, \
refused, an error or a wrong amount is not meant unless the words name it.
can't tell: the words could be read either way.
version: nothing but the program's own version number, build number or build date.

Answer with JSON only, one entry for each number: {"answers":[{"n":1,"is":"meant|not meant|can't tell|version","words":"the copy, or \
empty","why":"one sentence of at most 25 words that a person without the code understands"}]}"""


def _judge(ways: Sequence[Way], wish: Wish) -> int:
    """Fill in what is behind each difference. The tokens that it took."""
    open_ = [(way, one) for way in ways for one in way.differences]
    if not open_:
        return 0
    text = _words(wish)
    parts = [open_[i : i + _MOST_ASKED] for i in range(0, min(len(open_), 4 * _MOST_ASKED), _MOST_ASKED)]  # fmt: skip

    def put(part: list[tuple[Way, Difference]]) -> ask.Reply:
        rows = [f"{n}. {way.name}: {one.line()}" for n, (way, one) in enumerate(part, 1)]  # fmt: skip
        changed = sorted({way.name for way, _ in part if any("the way itself" in x for x in way.notes)})  # fmt: skip
        also = f"\n\nWhat goes these ways was changed too: {', '.join(changed)}" if changed else ""  # fmt: skip
        return ask.ask(QUESTION, f"{text}\n\n# What is different\n" + "\n".join(rows) + also, limit_s=_JUDGE_S)  # fmt: skip

    with ThreadPoolExecutor(4) as those:
        replies = list(those.map(put, parts))
    verdicts: dict[int, tuple[str, str]] = {}
    for part, reply in zip(parts, replies, strict=True):
        said = _answers(reply)
        for n, (_, one) in enumerate(part, 1):
            verdicts[id(one)] = _checked(said.get(n), one, wish, reply.why)
    for way in ways:
        if way.differences and wish.cut:
            way.notes.append(
                f"only the words of the newest {_COMMITS} commits were read"
            )
        if way.differences:
            _sum_up(way, [verdicts.get(id(one), (OPEN, "more differences than were asked about")) for one in way.differences])  # fmt: skip
    return sum(one.tokens_in + one.tokens_out for one in replies)


def _words(wish: Wish) -> str:
    """The first line of each commit always, and the rest as long as there is room."""
    left = _TEXT - sum(len(said.split("\n")[0]) for _, said in wish.commits)
    rows: list[str] = []
    for commit, said in wish.commits:
        first, _, rest = said.partition("\n")
        rest = rest.strip()[: max(0, min(left, 2500))]
        left -= len(rest)
        rows.append(f"{commit[:9]} {first}\n{rest}".strip())
    out = f"# The wish\n{wish.words.strip()[:6000] or '(nobody has written it down apart from the commits)'}"  # fmt: skip
    out += "\n\n# What the commits say\n" + "\n\n".join(rows)
    if wish.undone:
        out += "\n\n# Only the old version has these commits, so what they did is undone\n" + "\n".join(wish.undone[:40])  # fmt: skip
    return out


def _answers(reply: ask.Reply) -> dict[int, dict[str, Any]]:
    rows: object = (reply.answer or {}).get("answers")
    out: dict[int, dict[str, Any]] = {}
    for row in cast(list[object], rows) if isinstance(rows, list) else []:
        if isinstance(row, dict) and isinstance(n := cast(dict[str, Any], row).get("n"), int):  # fmt: skip
            out[n] = cast(dict[str, Any], row)
    return out


def _checked(row: dict[str, Any] | None, one: Difference, wish: Wish, why: str) -> tuple[str, str]:  # fmt: skip
    """What the answer is worth. Without the words it rests on, nothing was meant."""
    if row is None:
        return OPEN, f"no model could judge it ({why})" if why else "it wasn't judged"  # fmt: skip
    is_, copy, said = (str(row.get(key) or "").strip() for key in ("is", "words", "why"))  # fmt: skip
    if is_ == VERSION:
        sides = one.old or "", one.new or ""
        return (VERSION, "") if all(re.search(r"\d", x) for x in sides) else (OPEN, said)  # fmt: skip
    if is_ == MEANT:
        where = wish.where(copy) if len(copy) >= 8 else None
        if where is None:
            return OPEN, "what it was said to rest on stands nowhere"
        return MEANT, f"“{' '.join(copy.split())}”" + (f" ({where})" if where else "")
    return (NOT_MEANT if is_ == NOT_MEANT else OPEN), said


def _sum_up(way: Way, verdicts: Sequence[tuple[str, str]]) -> None:
    both = list(zip(way.differences, verdicts, strict=True))
    for kind in (NOT_MEANT, OPEN):
        if those := [(one, said) for one, (is_, said) in both if is_ == kind]:
            way.state = UNASKED
            # The shortest that says something.
            shortest = min(those, key=lambda x: (EMPTY in (x[0].old, x[0].new), len(x[0].line())))  # fmt: skip
            more = f" · and {len(those) - 1} more" if len(those) > 1 else ""
            sure = "" if kind == NOT_MEANT else "perhaps: "
            why = f" · {shortest[1]}" if shortest[1] else ""
            way.said = f"{sure}{shortest[0].line()}{why}{more}"
            return
    way.state = ASKED
    said = dict.fromkeys(said for is_, said in verdicts if is_ == MEANT)
    way.said = "; ".join(list(said)[:2]) or "only the number of the version"


# --- what is kept ----------------------------------------------------------------------------------------------------


def _store(config: paths.HarnessPaths, root: Path) -> Path:
    """All worktrees of a repository have one."""
    return config.state / "ways" / f"{inbox.identity(content.common(root))}.json"


def _note(config: paths.HarnessPaths, root: Path, result: Result) -> None:
    file = _store(config, root)
    files.ensure_private_dir(file.parent, base=config.state)
    now = int(time.time())
    row = {
        "at": now,
        "project": content.common(root).parent.name,
        "old": result.old,
        "new": result.new,
        "seconds": result.seconds,
        "tokens": result.tokens,
        "why": result.why,
        "ways": {
            way.name: {
                "state": way.state,
                "said": way.said,
                "seconds": way.seconds,
                "notes": way.notes,
            }
            for way in result.ways
        },  # fmt: skip
    }

    def add(state: Any) -> Any:
        return {"runs": [*(one for one in state.get("runs", []) if one["at"] > now - KEPT_S), row]}  # fmt: skip

    files.update_state(file, add)


def rows(root: Path) -> list[dict[str, Any]]:
    """The runs of this project, the newest last."""
    config = paths.resolve()
    state = cast(dict[str, Any], files.read_state(_store(config, root), base=config.state))  # fmt: skip
    return state.get("runs", [])


def shown(result: Result) -> dict[str, Any]:
    """As JSON. A tuple with names would lose them."""
    ways = [{**asdict(way), "differences": [one._asdict() for one in way.differences]} for way in result.ways]  # fmt: skip
    return {**asdict(result), "ways": ways, "good": result.good}
