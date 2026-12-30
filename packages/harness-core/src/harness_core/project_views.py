import hashlib
import json
import re
import shutil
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
    late,
    leak,
    older,
    own_changes,
    paths,
    processes,
    screen,
    stopping,
    threads,
    where,
    where_shared,
    where_start,
    who_hears,
    work_graph,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import since

type Row = dict[str, Any]

_UNKNOWN: Final = re.compile(r"\b404\b|\bnot[ _]found\b|\bunknown\b", re.I)
UNKNOWN_S: Final = 6 * 3600
SLOW_S: Final = 600
SHARE: Final = 20
WHOLE_S: Final = 600
TOLD_S: Final = 3600
STANDS_S: Final = 3300
_ASKED: Final = (("map", "--parts"), ("ways", "--ways"))
_TIMES: Final = frozenset({"made", "since", "last", "at"})
_NAMES: Final = frozenset({"name", "does", "says", "project", "main_files", "at", "reads", "changes", "outside", "by", "within"})


_BROKEN: Final = (HarnessError, OSError, LookupError, TypeError, ValueError)


class Project(NamedTuple):
    name: str
    root: Path
    repos: dict[str, str]
    of: dict[tuple[str, str], int]
    commits: dict[str, str]
    made: float = 0
    whole: Sequence[str] = ()


def _drawn(state: Path) -> list[Path]:
    where_ = state / "where"
    return [at for folder in (where_ / "ours", where_) for at in sorted(folder.glob("*[0-9a-f].json"))]


def _around(its: Sequence[Path]) -> tuple[str, Path]:
    root = max([*its, *(one.parent for one in its)], key=lambda at: sum(at in (one, one.parent) for one in its))
    return root.name, root


def _homes(state: Path) -> dict[str, Path]:
    return {repo: root for repo, root in older.repositories(state).items() if root.is_dir()}


def _drawings(state: Path, homes: dict[str, Path] | None = None) -> list[Project]:
    if homes is None:
        homes = _homes(state)
    found: list[Project] = []
    new = set[str]()
    for at in _drawn(state):
        with suppress(HarnessError, OSError, LookupError, TypeError, AttributeError):
            kept = cast(Row, files.read_state(at))
            prefixes = cast(dict[str, str], kept.get("prefixes", {}))
            new |= prefixes.keys()
            if not prefixes:
                prefixes = {
                    repo: prefix
                    for repo, root in homes.items()
                    for prefix in kept["commits"]
                    if (kept["project"], prefix) in ((root.name, ""), (root.parent.name, f"{root.name}/"))
                }
                if new & prefixes.keys():
                    continue
            repos = {repo: prefix for repo, prefix in prefixes.items() if repo in homes}
            if not repos:
                continue
            part = {file: one["id"] for one in kept["parts"] for file in one["files"]}
            of = {(repo, file[len(prefix) :]): id_ for repo, prefix in repos.items() for file, id_ in part.items() if file.startswith(prefix)}
            commits = {} if kept.get("busy") else {repo: kept["commits"][prefix] for repo, prefix in prefixes.items()}
            found.append(Project(*_around([homes[repo] for repo in repos]), repos, of, commits, kept.get("made", 0)))
    return found


def projects(state: Path) -> list[Project]:
    from harness_core.where_shared import _group, _tips, _valid  # pyright: ignore[reportPrivateUsage]

    homes = _homes(state)
    best: dict[str, Project] = {}
    for one in sorted(_drawings(state, homes), key=lambda x: (-len(x.repos), -x.made)):
        if not any(one.repos.keys() <= other.repos.keys() for other in best.values()):
            best.setdefault(one.name, one)
    alone: dict[str, Project] = {}
    for one in best.values():
        if len(one.commits) == 1 and one.made > 0:
            repo = next(iter(one.commits))
            if one.repos == {repo: ""}:
                alone[repo] = one
    if not alone or len(homes) < 2:
        return sorted(best.values())
    known = {_group(one.commits, kind) for one in best.values() for kind in ("parts", "ways")}
    for at in (state / "where" / "ours").glob("*.last"):
        if at.stem in known:
            continue
        with suppress(*_BROKEN, AttributeError, RecursionError):
            row = cast(Row, files.read_state(at))
            prefixes = cast(dict[str, str], row["prefixes"])
            if row.get("busy") or len(prefixes) < 2 or not prefixes.keys() <= homes.keys():
                continue
            overlap = alone.keys() & prefixes.keys()
            if not overlap or not all(prefix.endswith("/") for prefix in prefixes.values()):
                continue
            tips = _tips(row)
            if at.stem != _group(tips, "parts") or not _valid(row, "parts", tips, exact=True):
                continue
            for repo in overlap:
                one = alone[repo]
                if one.made < row["made"] and one.commits[repo] == tips[repo]:
                    del best[one.name], alone[repo]
        if not alone:
            break
    return sorted(best.values())


def parts(state: Path, repos: Collection[str]) -> dict[tuple[str, str], int]:
    return next((one.of for one in projects(state) if one.repos.keys() & {*repos}), dict[tuple[str, str], int]())


def _folder(state: Path) -> Path:
    return state / "views"


def _digest(what: Any) -> str:
    return hashlib.sha256(json.dumps(what, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _signs(world: desk.World) -> str:
    works = sorted(who for who, state in world.states.items() if state in desk.WORKS)
    said = [[*one[:9], one.at] for one in world.lines], [[*one[:7], one.over > 0] for one in world.asks]
    marks = [(key, one.seen > 0, one.over > 0) for key, one in sorted(world.marks.items())]
    return _digest([where_shared.forms(), works, *said, marks, [row for _, row in world.readings.values()]])


def look(state: Path, world: desk.World, now: float) -> None:
    from harness_core import ticket_writer

    if not _drawn(state) or not _names(paths.resolve()):
        return
    at = _folder(state) / "looked.json"
    before = cast(Row, files.read_state(at, default={}))
    failed: Row = cast(Row, files.read_state(_folder(state) / "sent.json", default={})).get("failed") or {}
    if now < failed.get("again", 0):
        return
    from harness_core import change_follow

    links = ticket_writer.kept(state, change_follow.KEY).get(change_follow.KEY, {}).get("urls", {})
    signs = _digest([_signs(world), links])
    if before.get("signs") == signs and now - before.get("at", 0) < SLOW_S and not failed:
        return
    if not (failed or ticket_writer.writes(state, world)):
        return
    files.ensure_private_dir(at.parent, base=state)
    files.atomic_write(at, json.dumps({"signs": signs, "at": now}).encode())
    processes.apart([sys.executable, "-m", "harness_cli", "desk", "graph", "--send"])


def _names(config: paths.HarnessPaths) -> bool:
    private = leak.Denylist.load_optional(config.leak_denylist)
    return bool(private and (private.literals() or private.regexes()))


def _fit(body: Row) -> Row:

    def texts(what: Any, key: str = "") -> list[str]:
        if isinstance(what, dict):
            return [text for name, one in cast(Row, what).items() for text in texts(one, name)]
        if isinstance(what, list):
            return [text for one in cast(list[Any], what) for text in texts(one, key)]
        return [what] if isinstance(what, str) and key in _NAMES else []

    fine = work_graph.public(texts(body))

    def clean(what: Any, key: str = "") -> Any:
        if isinstance(what, dict):
            return {name: clean(one, name) for name, one in cast(Row, what).items()}
        if isinstance(what, list):
            return [said for one in cast(list[Any], what) if (said := clean(one, key)) != "" or one == ""]
        return fine.get(what, "") if isinstance(what, str) and key in _NAMES else what

    return cast(Row, clean(body))


def news(body: Row) -> tuple[str, str]:

    def without(what: Any, step: int) -> Any:
        if isinstance(what, list):
            return [without(one, step) for one in cast(list[Any], what)]
        if not isinstance(what, dict):
            return what
        row = cast(Row, what)
        clock = {name for name, one in row.items() if name in _TIMES and isinstance(one, int | float)}
        clock |= {"state"} if "machine" in row and not step else set[str]()
        kept = {name: without(one, step) for name, one in row.items() if name not in clock}
        return kept | ({name: row[name] // step for name in clock - {"made", "state"}} if step else {})

    return _digest(without(body, 0)), _digest(without(body, SLOW_S))


def _due(before: Row, now: Sequence[str], at: float) -> bool:
    return before.get("news") != now[0] or before.get("slow") != now[1] and at - before.get("at", 0) >= SLOW_S - 30


class _Maps:
    def __init__(self, config: paths.HarnessPaths, stop: stopping.Stopping) -> None:
        self.config, self.stop, self.now = config, stop, time.time()
        self.area = files.ensure_private_dir(_folder(config.state), base=config.state)
        self.kept = cast(Row, files.read_state(self.area / "maps.json", default={}))

    def keeps(self) -> None:
        files.atomic_write(self.area / "maps.json", json.dumps(self.kept).encode())

    def all(self, its: Sequence[Project]) -> None:
        for one in its:
            with suppress(*_BROKEN):
                self.map(one)
            self.keeps()

    def _asks(self, root: Path, what: str) -> Row:
        call = [sys.executable, "-m", "harness_cli", "where", what, "--json", "--repo", str(root)]
        try:
            done = self.stop.run(call, timeout=240, env=None)
            said: Any = json.loads(done.stdout) if not done.returncode else None
        except OSError, ValueError, subprocess.SubprocessError:
            return {}
        return cast(Row, said) if isinstance(said, dict) else {}

    def map(self, one: Project) -> None:
        at = _drawn_at(self.config.state, one)
        kept: Row = self.kept.setdefault(one.name, {})
        of: Row = kept.setdefault("of", {})
        with suppress(HarnessError):
            tips = where_shared.program(one.root).tips
            forms = where_shared.forms()
            changed = {kind for kind, form in forms.items() if kept.get("forms", {}).get(kind) != form}
            due = [(kind, what) for kind, what in _ASKED if kind in changed or of.get(kind) != tips or not at.is_file()]
            if not due:
                return
            if tips != one.commits and one.commits in ({}, of.get("map")):
                waits = SLOW_S if at.is_file() else 0
                if self.now - kept.setdefault("since", self.now) >= waits and self.now - kept.get("begun", 0) >= SLOW_S:
                    kept["begun"] = self.now
                    processes.apart([sys.executable, "-m", "harness_cli", "where", "--parts", "--repo", str(one.root)])
                self.keeps()
                return
            kept.pop("since", None)
            waits = max(SLOW_S if kept.get("asked") == tips else 0, SHARE * kept.get("took", 0))
            if not changed and self.now - kept.get("at", 0) < waits:
                return
            for kind in changed:
                of.pop(kind, None)
            kept |= {"asked": tips, "forms": forms, "at": self.now}
            self.keeps()
            began = time.time()
            said = {kind: self._asks(one.root, what) for kind, what in due}
            kept["took"] = time.time() - began
            was = _drawing(at)
            map_: Row = said.get("map") or was.get("map", {})
            now = next((it for it in _drawings(self.config.state) if map_ and (it.made, _commits(it)) == (map_["made"], _commits(map_))), None)
            if not now:
                of.pop("map", None)
                return
            new = {kind: body for kind, body in said.items() if body and _commits(body) == _commits(map_)}
            if new:
                bodies = {
                    kind: _fit({"format": 1, **{key: text for key, text in body.items() if key not in ("ok", "working", "named", "busy")}})
                    for kind, body in new.items()
                }
                rows = [[repo, path, id_] for (repo, path), id_ in now.of.items()]
                files.atomic_write(at, json.dumps({**was, **bodies, "parts": rows}, ensure_ascii=False).encode())
                for kind, body in new.items():
                    if where_shared.unfinished(body):
                        of.pop(kind, None)
                    else:
                        of[kind] = now.commits
                (self.area / "looked.json").unlink(missing_ok=True)


def _drawn_at(state: Path, one: Project) -> Path:
    return files.ensure_private_dir(_folder(state) / "data" / one.name, base=state) / "drawn.json"


def _drawing(at: Path) -> Row:
    if at.is_file():
        return cast(Row, files.read_state(at))
    commit, rows = cast(tuple[str, list[Any]], files.read_state(at.with_name("parts.list"), default=["", []]))
    map_, ways = (cast(Row, files.read_state(at.with_name(f"{kind}.json"), default={})) for kind in ("map", "ways"))
    return {"map": map_, "ways": ways, "parts": rows} if map_ and map_["commit"] == commit else {}


def _commits(of: Project | Row) -> list[str]:
    return sorted(one[:9] for one in of.commits.values()) if isinstance(of, Project) else sorted(str(of.get("commit", "")).split("+"))


class _Run:
    def __init__(self, config: paths.HarnessPaths, stop: stopping.Stopping) -> None:
        self.config, self.stop, self.now = config, stop, time.time()
        self.area = files.ensure_private_dir(_folder(config.state), base=config.state)
        self.sent = cast(Row, files.read_state(self.area / "sent.json", default={}))
        self.said: list[str] = []
        self.its: list[Project] = []
        self.failed: dict[str, tuple[Project, str]] = {}

    def keeps(self) -> None:
        files.atomic_write(self.area / "sent.json", json.dumps(self.sent).encode())

    def bodies(self, one: Project, world: desk.World) -> dict[str, Row]:
        at = _drawn_at(self.config.state, one)
        drawn: Row = {}
        with suppress(HarnessError, OSError, ValueError):
            drawn = _drawing(at)
        of = {(repo, path): id_ for repo, path, id_ in drawn.get("parts", ())}
        graph, _ = work_graph.whole(self.config.state, one.name, one.whole, of, world, page=True)
        commit = {"commit": drawn["map"]["commit"]} if drawn else {}
        found = {kind: body for kind in ("map", "ways") if (body := cast(Row, drawn.get(kind)))}
        found |= {"work": work_graph.work(graph) | commit, "live": work_graph.live(self.config.state, graph, one.repos)}
        return found

    def puts(self, one: Project, key: str, bodies: Mapping[str, Row]) -> None:
        before: Row = self.sent.setdefault("views", {}).setdefault(key, {})
        failed: HarnessError | None = None
        for kind, body in bodies.items():
            last_: Row = before.get(kind, {})
            if self.now < last_.get("again", 0) or not _due(last_, (is_ := news(body)), self.now):
                continue
            if kind == "map" and (places := self._places(one, body)):
                body = {**body, "places": places}
            at = self.area / "body.json"
            files.atomic_write(at, json.dumps(body, ensure_ascii=False).encode())
            try:
                colophon_tickets.call(["project", "view", "put", key, kind, "--file", str(at), "--json"], timeout=60)
            except colophon_tickets.TicketCallError as exc:
                if not _UNKNOWN.search(exc.reason):
                    failed = failed or exc
                    continue
                if not last_.get("again"):
                    self.said.append(f"{one.name}: Colophon doesn't know {kind} here yet ({exc.reason}).")
                before[kind] = {**last_, "again": self.now + UNKNOWN_S}
                self.keeps()
                continue
            before[kind] = {"news": is_[0], "slow": is_[1], "at": self.now}
            self.sent.setdefault("projects", {})[one.name] = {
                "repos": [*one.whole],
                "at": self.now,
                "place": f"in the project {key} of Colophon",
            }
            self.keeps()
            self.said.append(f"{one.name}: {kind} is in Colophon ({key}).")
        if failed:
            raise failed

    def _places(self, one: Project, body: Row) -> Row:
        at = _drawn_at(self.config.state, one).with_name("map.json")
        files.atomic_write(at, json.dumps(body, ensure_ascii=False).encode())
        kept = at.with_name("places.json")
        with suppress(HarnessError, OSError, subprocess.SubprocessError):
            done = self.stop.run(
                ["node", str(Path(__file__).with_name("layout.mjs")), str(at.parent)],
                timeout=120,
                env=None,
            )
            if done.returncode:
                sys.stderr.write(done.stderr)
                return {}
            if done.stdout:
                files.atomic_write(kept, done.stdout.encode())
            return cast(Row, files.read_state(kept))
        return {}

    def all(self) -> None:
        from harness_core import ticket_writer

        state = self.config.state
        world = desk.world(state, threads.machine())
        if not ticket_writer.writes(state, world):
            self.said.append("It isn't the turn of this machine. The one that writes the tickets sends.")
            return
        program = colophon_tickets.resolve_binary()
        if not program:
            raise HarnessError("colophon_not_installed")
        if not shutil.which(program):
            raise HarnessError("colophon_exec_failed")
        key_of, its = project_keys(state, _homes(state))
        keys: set[str] = set()
        for drawn in projects(state):
            key = key_of(drawn.repos)
            one = drawn._replace(whole=sorted({*drawn.repos, *its.get(key, ())}))
            try:
                if not key or key in keys:
                    self.said.append(f"{one.name}: nobody has said which project of Colophon it is, so nobody sees it there.")
                    continue
                keys.add(key)
                self.its.append(one)
                self.puts(one, key, self.bodies(one, world))
            except _BROKEN as exc:
                self.failed[one.name] = one, _why(exc)


def project_keys(state: Path, homes: Mapping[str, Path]) -> tuple[Callable[[Collection[str]], str], Mapping[str, set[str]]]:
    from harness_core import ticket_starts, ticket_writer

    named = {repo: key for repo, root in homes.items() if (key := older.project(root))}
    most = {
        repos[0]: key for key, repos in sorted(ticket_starts.leaves(ticket_writer.kept(state)).items(), reverse=True) if repos and key not in named.values()
    }

    def key_of(repos: Collection[str]) -> str:
        said = next((named[repo] for repo in sorted(repos) if repo in named), "")
        return said or min((most[repo] for repo in repos if repo in most), default="")

    its = defaultdict[str, set[str]](set)
    for repo in homes:
        its[key_of([repo])].add(repo)
    its.pop("", None)
    return key_of, its


def send(config: paths.HarnessPaths) -> list[str]:
    from harness_core import ticket_writer

    if not _names(config):
        return ["This machine has no list of private names, so nothing goes out from here."]
    area = files.ensure_private_dir(_folder(config.state), base=config.state)
    ticket_writer.prepares(config)
    with stopping.listening() as stop:
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        with _alone(area / "send.lock") as mine:
            if not mine:
                return ["Another run sends right now."]
            run = _Run(config, stop)
            try:
                run.all()
                _ended(run, "")
            except _BROKEN as exc:
                _ended(run, _why(exc))
        with _alone(area / "maps.lock") as mine:
            if mine:
                _Maps(config, stop).all(run.its)
    return run.said or ["Nothing is new since the last time."]


@contextmanager
def _alone(lock: Path) -> Generator[bool]:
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
    if isinstance(exc, colophon_tickets.TicketCallError):
        return f"Colophon hasn't taken it: {exc.reason}"
    return exc.code if isinstance(exc, HarnessError) else type(exc).__name__


def _ended(run: _Run, why: str) -> None:
    state, before = run.config.state, cast(Row, run.sent.get("failed") or {})
    was: Row = before.get("of", {})
    its: list[tuple[str, str, Project | None]] = [(name, why_, one) for name, (one, why_) in run.failed.items()]
    if why:
        its.append(("", why, None))
    of: Row = {**was} if why else {}
    of |= {
        name: {"why": screen.line(why_, 300), "since": was.get(name, {}).get("since", run.now), "repos": [*one.whole] if one else []} for name, why_, one in its
    }
    for name in {"", *was} - of.keys() if before else ():
        who_hears.matter(state, _matter(name), "", "")
    if not of:
        run.sent.pop("failed", None)
        run.keeps()
        return
    tries = before.get("tries", 0) + 1
    run.sent["failed"] = {"of": of, "tries": tries, "again": run.now + min(60 * 2**tries, TOLD_S)}
    run.keeps()
    for name, why_, one in its:
        run.said.append(f"{name}: {why_}" if name else why_)
        if run.now - of[name]["since"] >= TOLD_S:
            who_hears.matter(
                state,
                _matter(name),
                "PAGE",
                f"What people see of {name or 'the projects'} doesn't go out: {screen.line(why_, 200)}",
                folder=one.root if one else None,
            )


def _matter(name: str) -> str:
    return f"views.{_digest(name)}" if name else "views"


def still(state: Path, now: float) -> Iterator[tuple[str, Path, str]]:
    at = _folder(state) / "still.json"
    rows = _lacks(state, now, cast(Row, files.read_state(at, default={})))
    files.ensure_private_dir(at.parent, base=state)
    files.atomic_write(at, json.dumps(rows).encode())
    for key, row in sorted(rows.items()):
        old = [f"its {kind} is of {late.day(one['made'])}" if one["made"] else f"it has no {kind}" for kind, one in row["of"].items() if one["told"]]
        if old:
            yield key, Path(row["folder"]), f"The page of {key} in Colophon stands still although there is newer work: {' and '.join(old)}."


def _lacks(state: Path, now: float, before: Row) -> Row:
    from harness_core import ticket_writer

    world = desk.world(state, threads.machine())
    if not ticket_writer.writes(state, world):
        return {}
    homes = _homes(state)
    key_of, its = project_keys(state, homes)
    drawn: dict[str, Project] = {}
    for one in projects(state):
        drawn.setdefault(key_of(one.repos), one)
    failed: Row = cast(Row, files.read_state(_folder(state) / "sent.json", default={})).get("failed") or {}
    fails = {repo: one["since"] for one in failed.get("of", {}).values() for repo in one["repos"]}
    found: Row = {}
    for key in sorted({*its, *drawn} - {""}):
        one = drawn.get(key)
        repos = {*its.get(key, ()), *(one.repos if one else ())}
        was: Row = before.get(key, {})
        kept = {kind: row for kind, row in was.get("of", {}).items() if row["told"]}
        if since_ := [fails[repo] for repo in repos if repo in fails]:
            if kept and now - min(since_) < TOLD_S:
                found[key] = {**was, "of": kept}
            continue
        try:
            page = cast(Row, colophon_tickets.call(["project", "view", "get", key, "--json"], timeout=30))
            folder = one.root if one else _around_t3([homes[repo] for repo in repos])
            map_, work = cast(Row, page.get("map") or {}), cast(Row, page.get("work") or {})
            commits: list[str] = [*map_.get("commits", {}).values()]
            has = {homes[repo]: known for repo in repos if (known := own_changes.here(homes[repo], commits))}
            units = work_graph.look(state, one.name if one else "", repos, None, world, page=True).units
            draws = bool(one) or any(not unit.closed for unit in units) and (where_start.said(folder) or "").startswith(where_start.BEGINS)
            old = {"map": _map_is_old(has) if map_ else draws, "work": _work_is_old(work, units) if work else draws}
        except (*_BROKEN, AttributeError, sqlite3.Error):
            if kept:
                found[key] = {**was, "of": kept}
            continue
        of: Row = {}
        for kind, body in (("map", map_), ("work", work)):
            if old[kind]:
                made, last_ = body.get("made", 0), was.get("of", {}).get(kind, {})
                since_ = last_["since"] if last_.get("made") == made else now
                of[kind] = {"made": made, "since": since_, "told": now - since_ >= STANDS_S}
        if of:
            found[key] = {"folder": str(folder), "of": of}
    return found


def _around_t3(its: Sequence[Path]) -> Path:
    t3 = [Path(at) for _, at in threads.for_work()[0] if Path(at) != Path.home()]
    return max([*t3, *its], key=lambda at: sum(at in (one, one.parent) for one in its))


def _map_is_old(of: Mapping[Path, Sequence[str]]) -> bool:
    for root, known in of.items():
        with suppress(HarnessError):
            if calm_git.look(root, "rev-list", "--max-count=1", where.tip(root), "--not", *known).strip():
                return True
    return False


def _work_is_old(work: Row, units: Sequence[work_graph.Unit]) -> bool:
    if {unit["id"] for unit in work["units"] if unit["who"]} != {unit.id for unit in units if not unit.closed}:
        return True
    return any(work["made"] + SLOW_S < at for unit in units for at in (unit.since, 0 if unit.closed else unit.who.last))


def told(state: Path, world: desk.World, repos: Collection[str], now: float) -> str:
    with suppress(HarnessError, OSError, AttributeError, TypeError, LookupError):
        whose, _ = older.turn(state, world)
        if whose == "":
            return "People see nothing new of it right now: only a machine with a list of private names may send, and none has the turn."
        if whose != world.here:
            name = world.told.get(whose, ("", 0.0))[0] if whose else ""
            return f"What people see of it goes out from {name}." if name else ""
        kept = cast(Row, files.read_state(_folder(state) / "sent.json", default={}))
        fails = cast(list[Row], [*cast(Row, kept.get("failed") or {}).get("of", {}).values()])
        if no := next((row for row in fails if not row["repos"] or {*row["repos"]} & {*repos}), None):
            return f"What people see of it doesn't go out since {since(now - no['since'])}: {no['why']}"
        rows = cast(list[Row], [*kept.get("projects", {}).values()])
        if one := next((row for row in rows if {*row["repos"]} & {*repos}), None):
            return f"People see it {one['place']}, sent {since(now - one['at'])} ago."
    return ""
