"""What a person sees of a project goes out by itself: its map, the ways through it, the work and what is live.

The bodies come from where they are worked out anyway: `harness where --parts` and `--ways`, and `work_graph`. Here is only when they go, and
where to. The look that runs once a minute on every machine asks whether anything has happened (`look`), and begins a process of its own
if so (`send`). One machine sends for all projects, the one that writes the tickets. Nothing goes out that says the same as before.

Colophon takes each body by itself (`colophon project view put`). As long as the program there doesn't know that, all projects stand on one
page, which the machine that writes the tickets publishes. That page is private, always: no setting and no answer makes another one of it."""

import hashlib
import json
import re
import signal
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Generator, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    calm_git,
    colophon_tickets,
    desk,
    files,
    fs,
    late,
    leak,
    older,
    own_changes,
    paths,
    processes,
    project_page,
    screen,
    stopping,
    threads,
    walks,
    where,
    where_shared,
    where_start,
    who_hears,
    work_graph,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import since
from harness_core.walk_folder import Stop

type Row = dict[str, Any]

PAGE: Final = "project-map"
PRIVATE: Final = "private"
KEEP: Final = 5
"""So many versions of the page stay. One goes out nearly every minute, and nobody reads an old one."""
_UNKNOWN: Final = re.compile(r"\b404\b|\bnot[ _]found\b|\bunknown\b", re.I)
UNKNOWN_S: Final = 6 * 3600
"""So long a kind isn't sent again that Colophon doesn't know yet."""
SLOW_S: Final = 600
"""Who was at work when is told so often, if nothing else is new. The look runs so often as well when it sees nothing new: a commit on the
main line isn't among what it sees."""
SHARE: Final = 20
"""What took a minute isn't asked again before twenty of them are over, however often something lands."""
WHOLE_S: Final = 600
TOLD_S: Final = 3600
"""So long it may fail, or a page stand still, before the lead of the project hears of it."""
_ASKED: Final = (("map", "--parts"), ("ways", "--ways"))
_TIMES: Final = frozenset({"made", "since", "last", "at"})
_NAMES: Final = frozenset({"name", "does", "says", "project", "main_files", "at", "reads", "changes", "outside", "by", "within"})  # fmt: skip


_BROKEN: Final = (HarnessError, OSError, LookupError, TypeError, ValueError)


class Held(Stop):
    """Nothing goes out until somebody has looked."""


# ---- Which projects have a map ------------------------------------------------------------------------------------------


class Project(NamedTuple):
    """`repos` has the prefix of each repository in the map, and `of` the part of each file. `commits` is what the map was made of, for each
    repository by its first commit, and empty as long as another machine still makes it."""

    name: str
    root: Path
    repos: dict[str, str]
    of: dict[tuple[str, str], int]
    commits: dict[str, str]
    made: float = 0


def _drawn(state: Path) -> list[Path]:
    """The drawings on this machine: those that all machines share, and then what a version from before 27 December 2026 has left."""
    where_ = state / "where"
    return [at for folder in (where_ / "ours", where_) for at in sorted(folder.glob("*[0-9a-f].json"))]  # fmt: skip


def _around(its: Sequence[Path]) -> tuple[str, Path]:
    """The folder of a program and what it is called: its repository, or of several the folder that has most of them."""
    root = max([*its, *(one.parent for one in its)], key=lambda at: sum(at in (one, one.parent) for one in its))  # fmt: skip
    return root.name, root


def _homes(state: Path) -> dict[str, Path]:
    return {repo: root for repo, root in older.repositories(state).items() if root.is_dir()}  # fmt: skip


def projects(state: Path) -> list[Project]:
    """Those of which there is a drawing on this machine."""
    homes = _homes(state)
    found: list[Project] = []
    new = set[str]()
    for at in _drawn(state):
        with suppress(HarnessError, OSError, LookupError, TypeError, AttributeError):
            kept = cast(Row, files.read_state(at))
            prefixes = cast(dict[str, str], kept.get("prefixes", {}))
            new |= prefixes.keys()
            if not prefixes:
                # An old one goes by the names of folders, and counts only where no new one has any of it.
                prefixes = {repo: prefix for repo, root in homes.items() for prefix in kept["commits"] if (kept["project"], prefix) in ((root.name, ""), (root.parent.name, f"{root.name}/"))}  # fmt: skip
                if new & prefixes.keys():
                    continue
            repos = {repo: prefix for repo, prefix in prefixes.items() if repo in homes}
            if not repos:
                continue
            part = {file: one["id"] for one in kept["parts"] for file in one["files"]}
            of = {(repo, file[len(prefix) :]): id_ for repo, prefix in repos.items() for file, id_ in part.items() if file.startswith(prefix)}  # fmt: skip
            commits = {} if kept.get("busy") else {repo: kept["commits"][prefix] for repo, prefix in prefixes.items()}  # fmt: skip
            found.append(Project(*_around([homes[repo] for repo in repos]), repos, of, commits, kept.get("made", 0)))  # fmt: skip
    # A repository in the map of its whole project needs no second one, and one name is one project.
    best: dict[str, Project] = {}
    for one in sorted(found, key=lambda x: (-len(x.repos), -x.made)):
        if not any(one.repos.keys() <= other.repos.keys() for other in best.values()):
            best.setdefault(one.name, one)
    return sorted(best.values())


def parts(state: Path, repos: Collection[str]) -> dict[tuple[str, str], int]:
    """The part of each file in the map of these repositories, if there is one."""
    return next((one.of for one in projects(state) if one.repos.keys() & {*repos}), dict[tuple[str, str], int]())  # fmt: skip


# ---- When ---------------------------------------------------------------------------------------------------------------


def _folder(state: Path) -> Path:
    return state / "views"


def _digest(what: Any) -> str:
    return hashlib.sha256(json.dumps(what, sort_keys=True, default=str).encode()).hexdigest()[:16]  # fmt: skip


def _signs(world: desk.World) -> str:
    """All that says that something may have happened, without the clocks."""
    works = sorted(who for who, state in world.states.items() if state in desk.WORKS)
    said = [[*one[:9], one.at] for one in world.lines], [[*one[:7], one.over > 0] for one in world.asks]  # fmt: skip
    marks = [(key, one.seen > 0, one.over > 0) for key, one in sorted(world.marks.items())]  # fmt: skip
    return _digest([works, *said, marks, [row for _, row in world.readings.values()]])


def look(state: Path, world: desk.World, now: float) -> None:
    """Once a minute, from the look that runs anyway. It reads what lies there already, and begins a run only where something is new."""
    from harness_core import ticket_writer

    if not _drawn(state) or not _names(paths.resolve()):
        return
    at = _folder(state) / "looked.json"
    before = cast(Row, files.read_state(at, default={}))
    failed: Row = cast(Row, files.read_state(_folder(state) / "sent.json", default={})).get("failed") or {}  # fmt: skip
    if now < failed.get("again", 0):
        return
    signs = _signs(world)
    if before.get("signs") == signs and now - before.get("at", 0) < SLOW_S and not failed:  # fmt: skip
        return
    # Whoever has lost the turn has one more run, which takes back what had failed here.
    if not (failed or ticket_writer.writes(state, world)):
        return
    files.ensure_private_dir(at.parent, base=state)
    files.atomic_write(at, json.dumps({"signs": signs, "at": now}).encode())
    processes.apart([sys.executable, "-m", "harness_cli", "desk", "graph", "--send"])


# ---- What ---------------------------------------------------------------------------------------------------------------


def _names(config: paths.HarnessPaths) -> bool:
    """Whether this machine knows which names may not go out."""
    private = leak.Denylist.load_optional(config.leak_denylist)
    return bool(private and (private.literals() or private.regexes()))


def _fit(body: Row) -> Row:
    """A body without private names in what people read of it."""

    def texts(what: Any, key: str = "") -> list[str]:
        if isinstance(what, dict):
            return [text for name, one in cast(Row, what).items() for text in texts(one, name)]  # fmt: skip
        if isinstance(what, list):
            return [text for one in cast(list[Any], what) for text in texts(one, key)]
        return [what] if isinstance(what, str) and key in _NAMES else []

    fine = work_graph.public(texts(body))

    def clean(what: Any, key: str = "") -> Any:
        if isinstance(what, dict):
            return {name: clean(one, name) for name, one in cast(Row, what).items()}
        if isinstance(what, list):
            return [said for one in cast(list[Any], what) if (said := clean(one, key)) != "" or one == ""]  # fmt: skip
        return fine.get(what, "") if isinstance(what, str) and key in _NAMES else what

    return cast(Row, clean(body))


def news(body: Row) -> tuple[str, str]:
    """What a body says without all that only the clock changes, and the same with it, by steps of `SLOW_S`."""

    def without(what: Any, step: int) -> Any:
        if isinstance(what, list):
            return [without(one, step) for one in cast(list[Any], what)]
        if not isinstance(what, dict):
            return what
        row = cast(Row, what)
        clock = {name for name, one in row.items() if name in _TIMES and isinstance(one, int | float)}  # fmt: skip
        # Whether somebody has a turn right now changes with every answer.
        clock |= {"state"} if "machine" in row and not step else set[str]()
        kept = {name: without(one, step) for name, one in row.items() if name not in clock}  # fmt: skip
        return kept | ({name: row[name] // step for name in clock - {"made", "state"}} if step else {})  # fmt: skip

    return _digest(without(body, 0)), _digest(without(body, SLOW_S))


def _due(before: Row, now: Sequence[str], at: float) -> bool:
    """Whether it has to go out: something is new, or it's time to say again who was at work when."""
    return before.get("news") != now[0] or before.get("slow") != now[1] and at - before.get("at", 0) >= SLOW_S - 30  # fmt: skip


# ---- The maps -----------------------------------------------------------------------------------------------------------


class _Maps:
    """What `harness where` says of each program, laid down for the runs. To count what a large one has changed in a week takes a minute, so no
    run waits for it."""

    def __init__(self, config: paths.HarnessPaths, stop: stopping.Stopping) -> None:
        self.config, self.stop, self.now = config, stop, time.time()
        self.area = files.ensure_private_dir(_folder(config.state), base=config.state)
        self.data = files.ensure_private_dir(self.area / "data", base=config.state)
        self.kept = cast(Row, files.read_state(self.area / "maps.json", default={}))

    def keeps(self) -> None:
        files.atomic_write(self.area / "maps.json", json.dumps(self.kept).encode())

    def all(self, its: Sequence[Project]) -> None:
        for one in its:
            with suppress(*_BROKEN):
                self.map(one)
            self.keeps()

    def _asks(self, root: Path, what: str) -> Row:
        """What `harness where` says of this program. A version that doesn't know the question has nothing to say."""
        call = [sys.executable, "-m", "harness_cli", "where", what, "--json", "--repo", str(root)]  # fmt: skip
        try:
            done = self.stop.run(call, timeout=240, env=None)
            said: Any = json.loads(done.stdout) if not done.returncode else None
        except OSError, ValueError, subprocess.SubprocessError:
            return {}
        return cast(Row, said) if isinstance(said, dict) else {}

    def map(self, one: Project) -> None:
        """The map and the ways of the program for each new commit on the main line, once somebody has made the map for it. If nobody has for
        `SLOW_S`, it is begun from here."""
        folder = files.ensure_private_dir(self.data / one.name, base=self.config.state)
        kept: Row = self.kept.setdefault(one.name, {})
        of: Row = kept.setdefault("of", {})
        with suppress(HarnessError):
            tips = where_shared.program(one.root).tips
            due = [(kind, what) for kind, what in _ASKED if of.get(kind) != tips]
            if not due:
                return
            if tips != one.commits and one.commits in ({}, of.get("map")):
                # What is drawn has gone out. It counts from the first landing since, or a busy day would never get a map.
                waits = SLOW_S if (folder / "map.json").is_file() else 0
                if self.now - kept.setdefault("since", self.now) >= waits and self.now - kept.get("begun", 0) >= SLOW_S:  # fmt: skip
                    kept["begun"] = self.now
                    processes.apart([sys.executable, "-m", "harness_cli", "where", "--parts", "--repo", str(one.root)])  # fmt: skip
                self.keeps()
                return
            kept.pop("since", None)
            waits = max(SLOW_S if kept.get("asked") == tips else 0, SHARE * kept.get("took", 0))  # fmt: skip
            if self.now - kept.get("at", 0) < waits:
                return
            # Noted before, so that what doesn't answer isn't asked every minute.
            kept |= {"asked": tips, "at": self.now}
            self.keeps()
            began = time.time()
            for kind, what in due:
                if body := self._asks(one.root, what):
                    body = _fit({"format": 1, **{key: said for key, said in body.items() if key not in ("ok", "working", "named")}})  # fmt: skip
                    files.atomic_write(folder / f"{kind}.json", json.dumps(body, ensure_ascii=False).encode())  # fmt: skip
                    of[kind] = tips
                    # So the next look begins a run, also if nothing else is new.
                    (self.area / "looked.json").unlink(missing_ok=True)
                    if kind == "map":
                        # A part has another number in the next map. So whoever speaks of parts means the map that was sent last.
                        rows = [[repo, path, id_] for (repo, path), id_ in parts(self.config.state, one.repos).items()]  # fmt: skip
                        files.atomic_write(folder / "parts.list", json.dumps([body.get("commit", ""), rows]).encode())  # fmt: skip
            kept["took"] = round(time.time() - began)


# ---- One run ------------------------------------------------------------------------------------------------------------


class _Run:
    def __init__(self, config: paths.HarnessPaths, stop: stopping.Stopping) -> None:
        self.config, self.stop, self.now = config, stop, time.time()
        self.area = files.ensure_private_dir(_folder(config.state), base=config.state)
        self.data = files.ensure_private_dir(self.area / "data", base=config.state)
        self.sent = cast(Row, files.read_state(self.area / "sent.json", default={}))
        self.said: list[str] = []
        # The projects that people see, if it's the turn of this machine, and those of which something didn't go out, with why.
        self.its: list[Project] = []
        self.failed: dict[str, tuple[Project, str]] = {}

    def keeps(self) -> None:
        files.atomic_write(self.area / "sent.json", json.dumps(self.sent).encode())

    def bodies(self, one: Project, world: desk.World) -> dict[str, Row]:
        folder = files.ensure_private_dir(self.data / one.name, base=self.config.state)
        commit, rows = "", list[tuple[str, str, int]]()
        with suppress(HarnessError, OSError, ValueError):
            commit, rows = cast(tuple[str, list[tuple[str, str, int]]], files.read_state(folder / "parts.list", default=["", []]))  # fmt: skip
        graph, _ = work_graph.whole(self.config.state, one.name, one.repos.keys(), {(repo, path): id_ for repo, path, id_ in rows}, world)  # fmt: skip
        found: dict[str, Row] = {}
        its = {"work": work_graph.work(graph) | ({"commit": commit} if commit else {}), "live": work_graph.live(self.config.state, graph)}  # fmt: skip
        for kind, body in its.items():
            files.atomic_write(folder / f"{kind}.json", json.dumps(body, ensure_ascii=False).encode())  # fmt: skip
        for kind in ("map", "ways"):
            if body := cast(Row, files.read_state(folder / f"{kind}.json", default={})):
                found[kind] = body
        return found | its

    # --- to Colophon, each by itself

    def puts(self, one: Project, key: str, bodies: Mapping[str, Row]) -> None:
        before: Row = self.sent.setdefault("views", {}).setdefault(key, {})
        failed: HarnessError | None = None
        for kind, body in bodies.items():
            last_: Row = before.get(kind, {})
            if self.now < last_.get("again", 0) or not _due(last_, (is_ := news(body)), self.now):  # fmt: skip
                continue
            if kind == "map" and (places := self._places(one)):
                body = {**body, "places": places}
            at = self.area / "body.json"
            files.atomic_write(at, json.dumps(body, ensure_ascii=False).encode())
            try:
                # harness: allow-loop-io five bodies at the most, and only those that say something new
                colophon_tickets.call(["project", "view", "put", key, kind, "--file", str(at), "--json"], timeout=60)  # fmt: skip
            except colophon_tickets.TicketCallError as exc:
                # One that isn't taken stops none of the others.
                if not _UNKNOWN.search(exc.reason):
                    failed = failed or exc
                    continue
                if not last_.get("again"):
                    self.said.append(f"{one.name}: Colophon doesn't know {kind} here yet ({exc.reason}).")  # fmt: skip
                before[kind] = {**last_, "again": self.now + UNKNOWN_S}
                self.keeps()
                continue
            before[kind] = {"news": is_[0], "slow": is_[1], "at": self.now}
            self._went(one, f"in the project {key} of Colophon")
            self.said.append(f"{one.name}: {kind} is in Colophon ({key}).")
        if failed:
            raise failed

    def _places(self, one: Project) -> Row:
        """Where the parts lie, so that they stay where a person knows them."""
        with suppress(HarnessError, OSError):
            project_page.draw(self.data, self.area / "index.html")
            return cast(Row, files.read_state(self.data / one.name / "places.json", default={}))  # fmt: skip
        return {}

    def _went(self, one: Project, place: str) -> None:
        self.sent.setdefault("projects", {})[one.name] = {"repos": [*one.repos], "at": self.now, "place": place}  # fmt: skip
        self.keeps()

    # --- to the one page

    def page(self, its: Mapping[str, tuple[Project, Mapping[str, Row]]]) -> None:
        is_ = [_digest(all_) for all_ in zip(*(news(body) for _, bodies in its.values() for _, body in sorted(bodies.items())), strict=True)]  # fmt: skip
        before: Row = self.sent.setdefault("page", {})
        if not _due(before, is_, self.now):
            return
        if "at" not in before and not all("map" in bodies for _, bodies in its.values()):  # fmt: skip
            # The first page isn't one without maps, unless they don't come.
            if self.now - before.setdefault("begun", self.now) < SLOW_S:
                self.said.append(
                    "The maps come first, and the page with the next look."
                )
                return
        out = self.area / "out"
        fs.owned_tree(out, root=self.config.state)
        folder = files.ensure_private_dir(out / "site", base=self.config.state)
        try:
            project_page.draw(self.data, folder / "index.html")
            url = self._publishes(folder, before.get("url", ""))
        finally:
            fs.owned_tree(out, root=self.config.state)
        before |= {"news": is_[0], "slow": is_[1], "at": self.now, "url": url}
        for one, _ in its.values():
            self._went(one, f"at {url}")
        self.said.append(f"{', '.join(its)}: {url}")
        if before.get("keep") != KEEP:
            done = colophon_tickets.run(["keep-versions", PAGE, str(KEEP), "--yes"], timeout=60)  # fmt: skip
            if not done.returncode:
                before["keep"] = KEEP
        self.keeps()

    def _publishes(self, folder: Path, was: str) -> str:
        """Send the page, and see that nobody can open it who isn't signed in."""

        def there() -> dict[str, str]:
            return next((site for site in colophon_tickets.list_sites(timeout=30) if site["slug"] == PAGE), dict[str, str]())  # fmt: skip

        site = there()
        if was and site.get("url") != was:
            raise Held(f"The page {was} isn't in the workspace that is signed in here, so nothing goes out. Which one is it? `colophon switch` says it.")  # fmt: skip
        # Always with its access: if somebody deletes the page right now, Colophon would make one that others can open.
        done = colophon_tickets.publish_folder(folder, PAGE, name="" if site else "Projects", visibility=PRIVATE, key="", timeout=120, stopping=self.stop)  # fmt: skip
        if done.returncode:
            raise Stop(f"Colophon hasn't taken the page: {colophon_tickets.ticket_reason(done.stderr or done.stdout)}")  # fmt: skip
        url = site.get("url") or there().get("url", "")
        if not url:
            raise Stop("The page isn't in Colophon's list after it was sent.")
        walks.Service(self.config, self.stop, signed_out=True).door(url, "index.html", (0, ""), "", everyone=False)  # fmt: skip
        return url

    # --- all of it

    def all(self) -> None:
        from harness_core import ticket_writer

        state = self.config.state
        world = desk.world(state, threads.machine())
        if not ticket_writer.writes(state, world):
            self.said.append("It isn't the turn of this machine. The one that writes the tickets sends.")  # fmt: skip
            return
        direct = _takes_views()
        key_of = _keys(state, _homes(state))
        on_page: dict[str, tuple[Project, Mapping[str, Row]]] = {}
        keys: set[str] = set()
        for one in projects(state):
            try:
                key = key_of(one.repos) if direct else ""
                if direct and (not key or key in keys):
                    self.said.append(f"{one.name}: nobody has said which project of Colophon it is, so nobody sees it there.")  # fmt: skip
                    continue
                keys.add(key)
                self.its.append(one)
                bodies = self.bodies(one, world)
                if direct:
                    self.puts(one, key, bodies)
                else:
                    on_page[one.name] = one, bodies
            except _BROKEN as exc:
                # What can't be read or sent of one project takes nothing from the others.
                self.failed[one.name] = one, _why(exc)
        if on_page:
            self.page(on_page)


def _keys(state: Path, homes: Mapping[str, Path]) -> Callable[[Collection[str]], str]:
    """Which project in Colophon some repositories are: as somebody has said it for one of them, or else the one whose tickets are worked on
    there most."""
    from harness_core import ticket_starts, ticket_writer

    # Tickets of one project are now and then worked on in the repository of another one. That doesn't make it theirs.
    most = {repos[0]: key for key, repos in sorted(ticket_starts.leaves(ticket_writer.kept(state)).items(), reverse=True) if repos}  # fmt: skip

    def key_of(repos: Collection[str]) -> str:
        said = next((key for repo in sorted(repos) if (key := older.project(homes[repo]))), "")  # fmt: skip
        return said or min((most[repo] for repo in repos if repo in most), default="")

    return key_of


def _takes_views() -> bool:
    """Whether the program of Colophon here can take each body by itself."""
    done = colophon_tickets.run(["help", "project"], timeout=20)
    return "project view put" in done.stdout


def send(config: paths.HarnessPaths) -> list[str]:
    """Send what is new, for every project whose turn it is here. Of two runs at once the second one ends."""
    from harness_core import ticket_writer

    if not _names(config):
        return ["This machine has no list of private names, so nothing goes out from here."]  # fmt: skip
    area = files.ensure_private_dir(_folder(config.state), base=config.state)
    ticket_writer.prepares(config)
    with stopping.listening() as stop:
        # Whatever hangs, the next look can begin again.
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        with _alone(area / "send.lock") as mine:
            if not mine:
                return ["Another run sends right now."]
            run = _Run(config, stop)
            try:
                run.all()
                _ended(run, "")
            except _BROKEN as exc:
                _ended(run, _why(exc), held=isinstance(exc, Held))
        # The next run can begin while this one still looks after the maps.
        with _alone(area / "maps.lock") as mine:
            if mine:
                _Maps(config, stop).all(run.its)
    return run.said or ["Nothing is new since the last time."]


@contextmanager
def _alone(lock: Path) -> Generator[bool]:
    """Whether nobody else is at it. It has `WHOLE_S`, and then the process ends."""
    with ExitStack() as held:
        try:
            held.enter_context(files.exclusive_lock(lock, timeout_s=0))
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise
            yield False
            return
        signal.alarm(WHOLE_S)
        yield True
        signal.alarm(0)


def _why(exc: Exception) -> str:
    if isinstance(exc, Stop):
        return " ".join(exc.lines)
    if isinstance(exc, colophon_tickets.TicketCallError):
        return f"Colophon hasn't taken it: {exc.reason}"
    return exc.code if isinstance(exc, HarnessError) else type(exc).__name__


def _ended(run: _Run, why: str, *, held: bool = False) -> None:
    """Note how it went, for each project by itself, and with `why` for all of them together. Whoever leads the project hears of what has
    failed for an hour, and whoever leads the harness of what is about all, at once if only somebody can say how it goes on."""
    state, before = run.config.state, cast(Row, run.sent.get("failed") or {})
    was: Row = before.get("of", {})
    its: list[tuple[str, str, Project | None]] = [(name, why_, one) for name, (one, why_) in run.failed.items()]  # fmt: skip
    if why:
        its.append(("", why, None))
    # A run that got nowhere says nothing new of a single project.
    of: Row = {**was} if why else {}
    of |= {name: {"why": screen.line(why_, 300), "since": was.get(name, {}).get("since", run.now), "repos": [*one.repos] if one else []} for name, why_, one in its}  # fmt: skip
    for name in {"", *was} - of.keys() if before else ():
        # harness: allow-loop-io the few that had failed
        who_hears.matter(state, _matter(name), "", "")
    if not of:
        run.sent.pop("failed", None)
        run.keeps()
        return
    tries = before.get("tries", 0) + 1
    run.sent["failed"] = {"of": of, "tries": tries, "again": run.now + min(60 * 2**tries, TOLD_S)}  # fmt: skip
    run.keeps()
    for name, why_, one in its:
        run.said.append(f"{name}: {why_}" if name else why_)
        if held or run.now - of[name]["since"] >= TOLD_S:
            who_hears.matter(state, _matter(name), "PAGE", f"What people see of {name or 'the projects'} doesn't go out: {screen.line(why_, 200)}", folder=one.root if one else None)  # fmt: skip


def _matter(name: str) -> str:
    """The other machines take only plain letters here, and a project can be called anything."""
    return f"views.{_digest(name)}" if name else "views"


# ---- Whether a page stands still ----------------------------------------------------------------------------------------


def still(state: Path, now: float) -> Iterator[tuple[str, Path, str]]:
    """Each project whose page has stood still for an hour although there is new work: its key, its folder and what is old there.

    It goes by what Colophon has and by the project itself, never by what this machine believes to have sent: what isn't drawn, or is nobody's
    turn, leaves no trace here. It says nothing of a page that can't be read, and of one whose sending fails `_ended` speaks."""
    from harness_core import ticket_writer

    world = desk.world(state, threads.machine())
    if not ticket_writer.writes(state, world):
        return
    homes, its = _homes(state), defaultdict[str, list[str]](list)
    key_of = _keys(state, homes)
    for repo in homes:
        its[key_of([repo])].append(repo)
    failed: Row = cast(Row, files.read_state(_folder(state) / "sent.json", default={})).get("failed") or {}  # fmt: skip
    fails = {repo for one in failed.get("of", {}).values() for repo in one["repos"]}
    for key, repos in sorted(its.items()):
        if not key or fails & {*repos}:
            continue
        with suppress(*_BROKEN, AttributeError, sqlite3.Error):
            # harness: allow-loop-io one question for each project, once an hour
            page = cast(Row, colophon_tickets.call(["project", "view", "get", key, "--json"], timeout=30))  # fmt: skip
            map_: Row = page.get("map") or {}
            work: Row = page.get("work") or {}
            commits: list[str] = [*map_.get("commits", {}).values()]
            has = {homes[repo]: (repo, own_changes.here(homes[repo], commits)) for repo in repos}  # fmt: skip
            # Another program can have its tickets in this project as well. The page is that of the one whose commits its map has.
            of = {root: one for root, one in has.items() if one[1]} or has
            _, folder = _around([*of])
            # A program that nobody can draw has no page.
            if not map_ and not (where_start.said(folder) or "").startswith(where_start.BEGINS):  # fmt: skip
                continue
            old: list[str] = []
            # A map of which no commit is here can't be compared.
            if (not map_ or any(known for _, known in of.values())) and _map_is_old({root: known for root, (_, known) in of.items()}, now):  # fmt: skip
                old.append(f"its map is of {late.day(map_['made'])}" if map_ else "it has no map")  # fmt: skip
            if _work_is_old(state, world, [repo for repo, _ in of.values()], work.get("made", 0), now):  # fmt: skip
                old.append(f"its work is of {late.day(work['made'])}" if work else "it has no work")  # fmt: skip
            if old:
                yield key, folder, f"The page of {key} in Colophon stands still although there is newer work: {' and '.join(old)}."  # fmt: skip


def _map_is_old(of: Mapping[Path, Sequence[str]], now: float) -> bool:
    """Whether something landed more than an hour ago that the map lacks, by the commits that it has of each repository. When it landed says
    Git's own log of the line: a commit can be days older than that."""
    for root, known in of.items():
        with suppress(HarnessError):
            # harness: allow-loop-io the few repositories of one project
            raw = calm_git.look(root, "rev-list", "--timestamp", "--max-count=1000", where.tip(root), "--not", *known)  # fmt: skip
            new = {oid: float(at) for at, oid in (row.split() for row in raw.decode().splitlines())}  # fmt: skip
            landed = [when for oid, when in _landed(root).items() if oid in new]
            if new and now - min(landed, default=max(new.values())) > TOLD_S:
                return True
    return False


def _landed(root: Path) -> dict[str, float]:
    found: dict[str, float] = {}
    for ref in own_changes.lines_of(root):
        with suppress(HarnessError):
            found |= work_graph.tips_since(root, ref)
    return found


def _work_is_old(state: Path, world: desk.World, repos: Collection[str], made: float, now: float) -> bool:  # fmt: skip
    """Whether an open piece has moved more than an hour ago, and the page doesn't know it. These times stand on the page, by steps of
    `SLOW_S`, so whatever is newer by more than that has to have gone out. Of a quiet project none is."""
    units = work_graph.look(state, repos=repos, world=world).units
    times = [at for unit in units for at in (unit.since, 0 if unit.closed else unit.who.last)]  # fmt: skip
    return any(made + SLOW_S < at < now - TOLD_S for at in times)


def last(state: Path, repos: Collection[str], now: float) -> Row:
    """The body `work` of this project as it was worked out here last, for whoever has no time to do it anew. Empty if it is older than two
    looks, or if another machine does it."""
    with suppress(HarnessError, OSError, AttributeError, TypeError, LookupError):
        for one in projects(state):
            if one.repos.keys() & {*repos}:
                body = cast(Row, files.read_state(_folder(state) / "data" / one.name / "work.json", default={}))  # fmt: skip
                return body if now - body.get("made", 0) < 2 * SLOW_S else {}
    return {}


def told(state: Path, world: desk.World, repos: Collection[str], now: float) -> str:
    """One line for whoever looks at the graph: when it went out last if this machine sends, and else which one does."""
    with suppress(HarnessError, OSError, AttributeError, TypeError, LookupError):
        whose, _ = older.turn(state, world)
        if whose == "":
            return "People see nothing new of it right now: only a machine with a list of private names may send, and none has the turn."  # fmt: skip
        if whose != world.here:
            name = world.told.get(whose, ("", 0.0))[0] if whose else ""
            return f"What people see of it goes out from {name}." if name else ""
        kept = cast(Row, files.read_state(_folder(state) / "sent.json", default={}))
        fails = cast(list[Row], [*cast(Row, kept.get("failed") or {}).get("of", {}).values()])  # fmt: skip
        if no := next((row for row in fails if not row["repos"] or {*row["repos"]} & {*repos}), None):  # fmt: skip
            return f"What people see of it doesn't go out since {since(now - no['since'])}: {no['why']}"  # fmt: skip
        rows = cast(list[Row], [*kept.get("projects", {}).values()])
        if one := next((row for row in rows if {*row["repos"]} & {*repos}), None):
            return f"People see it {one['place']}, sent {since(now - one['at'])} ago."
    return ""
