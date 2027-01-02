import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
from collections import Counter
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass, field, replace
from fnmatch import fnmatchcase
from functools import partial
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, cast

from harness_core import (
    calm_git,
    content,
    desk,
    files,
    neighbours,
    older_told,
    own_changes,
    paths,
    processes,
    readings,
    stays,
    threads,
    who_has,
    who_hears,
    who_made,
    who_read,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak import registration
from harness_core.leak.repository import Repository
from harness_core.run_service import Stop
from harness_core.threads import Address

if TYPE_CHECKING:
    from harness_core import landing, live_route

type Row = dict[str, Any]

SECTION: Final = "live"
NOBODY, LEAD, PERSON = "nobody", "lead", "person"
EACH, LANDED = "each", "landed"

FIRST, ASKS, GOES, WATCHED = "looked at first", "waits for a yes", "going out", "watched"
LIVE, NOT_OUT, BACK, NO_WAY = "live", "not out", "went back", "worse, and not back"
OPEN: Final = frozenset({FIRST, ASKS, GOES, WATCHED})
AHEAD, FOLLOWS = "looked at while the last one is watched", "looked at, and goes next"
NEXT: Final = frozenset({AHEAD, FOLLOWS})

SEEN_S, LOOK_S = 60, 300
QUICK_S: Final = 600
AGAIN: Final = os.EX_TEMPFAIL
LATE_S: Final = 600
REMOTE: Final = "origin/"
LOOKS: Final = (0, 60, 120)
LATER_S: Final = (1800, 3600, 7200)
AWAY_S: Final = 600
SURE_S: Final = 10
COUNTS_S: Final = 2
KEPT: Final = 400
_LOOKED, _NEXT_LOCK = "looked.json", "next.lock"
_RELEASE_PUT: Final = "harness release put $COMMIT $PLACE"
_RETRY_PUT: Final = "harness release put --if-still $LIVE $COMMIT $PLACE"
_CATCH_UP: Final = "harness release put --if-still $LIVE --after $AFTER $COMMIT $PLACE"
_INTERRUPTED_LIVE: Final = "It broke off in the middle, and it runs."

_TIME: Final = re.compile(r"(\d+)\s*([smh])")
_HEX: Final = re.compile(r"\b[0-9a-f]{7,40}\b")
_PLACE: Final = re.compile(r"([\w@.+-]+)\s+([0-9a-f]{7,40})")
_AWAY: Final = re.compile(r"([\w@.+-]+)\s+away\b[ :,]*(.*)")
_GIVEN: Final = re.compile(r"\bCOMMIT\b")
_NAMED: Final = re.compile(r"([\w./@+-]*\w\.\w+)(?::\d+)?")
_DATA: Final = re.compile(r"(^|/)(alembic/versions|migrations?|db/migrate)/")
_YES: Final = re.compile(r"\W*(yes|ok|okay|go)\b", re.IGNORECASE)
_NO: Final = re.compile(r"\W*(no|not|stop|wait)\b", re.IGNORECASE)
_SAY_YES, _SAY_NO = "Yes, it may go live", "No, leave it as it is"
_REFUSED: Final = "A reader has said no while it was looked at: "
_HELD: Final = "Release on hold: "
_WENT: Final = ("Went back", "COULD NOT GO BACK")
_STEP: Final = re.compile(r"^([\w@.+-]+: )?STEP ")
_NOT_GONE: Final = "Nobody could go one of its main ways, so nobody has seen it work"
_MENDS: Final = re.compile(r"^Mends: *(LIVE-[0-9a-f]{6})\b", re.MULTILINE)
_LOOKS_ONLY: Final = frozenset(".md .rst .txt .css .scss .sass .less .svg .png .jpg .jpeg .webp .gif .ico .woff .woff2".split())


class Plan(NamedTuple):
    put: str = ""
    seen: str = ""
    back: str = ""
    look: str = ""
    quick: str = ""
    check: str = ""
    yes: str = LEAD
    read: str = EACH
    on: str = ""
    line: str = ""
    limit_s: int = 1800
    aside: tuple[str, ...] = ()
    staging: str | Literal[True] = ""
    repositories: tuple[str, ...] = ()
    promotion: str = "manual"
    via: str = ""

    @property
    def packaged(self) -> bool:
        return self.put == _RELEASE_PUT

    def available(self, root: Path) -> bool:
        return all(_there(command, root) for command in (self.put, self.seen, self.check, self.back, self.look) if command)


class Unseen(HarnessError):
    def __init__(self, code: str, said: str) -> None:
        super().__init__(code)
        self.said = said


class Held(Unseen):
    def __init__(self, why: str) -> None:
        super().__init__("live_held", _HELD + why)


@dataclass
class Run:
    id: str
    old: str
    new: str
    at: float
    state: str = FIRST
    unsure: bool = False
    does: str = ""
    since: float = 0
    why: str = ""
    by: str = ""
    title: str = ""
    commits: int = 0
    yes: str = ""
    seen_at: float = 0
    ended: float = 0
    known: list[str] = field(default_factory=list[str])
    later: int = 0
    places: dict[str, str] = field(default_factory=dict[str, str])
    away: dict[str, str] = field(default_factory=dict[str, str])
    steps: list[str] = field(default_factory=list[str])
    notes: list[str] = field(default_factory=list[str])
    asks: dict[str, str] = field(default_factory=dict[str, str])
    alone: list[str] = field(default_factory=list[str])
    was: dict[str, str] = field(default_factory=dict[str, str])
    had: list[str] = field(default_factory=list[str])
    missed: list[str] = field(default_factory=list[str])
    outstanding: list[str] = field(default_factory=list[str])
    diverged: list[str] = field(default_factory=list[str])
    retry_at: float = 0
    batch: str = ""
    policy: str = ""
    previous: str = ""
    installations: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    attempts: dict[str, str] = field(default_factory=dict[str, str])
    decision: str = ""
    told: list[str] = field(default_factory=list[str])

    @property
    def key(self) -> str:
        return f"LIVE-{self.id}"


def names_commit(command: str) -> bool:
    return bool(_GIVEN.search(command))


def _wrong(key: str, reason: str) -> HarnessError:
    return workspace_policy.invalid(".harness.toml", f"{SECTION}.{key}", reason)


def read(table: Mapping[str, Any]) -> Plan:
    texts = (
        "put",
        "seen",
        "back",
        "look",
        "quick",
        "check",
        "yes",
        "read",
        "on",
        "line",
        "limit",
        "staging",
        "promotion",
        "via",
    )
    for key, value in table.items():
        if key == "coordination" and value == "required":
            continue
        if key in ("aside", "repositories"):
            if not isinstance(value, list) or not all(isinstance(x, str) and x for x in cast(list[object], value)):
                raise _wrong(key, "expected_a_list_of_paths")
        elif key not in texts:
            raise _wrong(key, "unknown_key")
        elif not isinstance(value, str) or not value.strip() or "\0" in value:
            raise _wrong(key, "expected_text")
    if (yes := table.get("yes", LEAD)) not in (NOBODY, LEAD, PERSON):
        raise _wrong("yes", "expected_nobody_lead_or_person")
    if table.get("read", EACH) not in (EACH, LANDED):
        raise _wrong("read", "expected_each_or_landed")
    if not (at := _TIME.fullmatch(str(table.get("limit", "30m")))):
        raise _wrong("limit", "expected_a_time_such_as_30m")
    said = {key: str(table[key]) for key in texts if key in table and key != "limit"}
    seconds = int(at[1]) * {"s": 1, "m": 60, "h": 3600}[at[2]]
    how = Plan(**{**said, "yes": yes}, limit_s=seconds, aside=tuple(table.get("aside", ())), repositories=tuple(table.get("repositories", ())))
    if how.repositories and not how.staging:
        if len(how.repositories) < 2:
            raise _wrong("repositories", "expected_a_multi_repository_hand_in_or_staging_file")
        how = how._replace(staging=True)
    if "promotion" in table and not how.staging or how.promotion not in ("manual", "predict", "automatic"):
        raise _wrong("promotion", "expected_manual_predict_or_automatic_with_staging")
    if bool(how.staging) != bool(how.repositories) or how.staging and not all((how.put, how.seen, how.back, how.look, how.check, how.line)):
        raise _wrong("staging", "expected_repositories_line_check_put_seen_back_look")
    if how.promotion == "automatic" and how.yes != NOBODY:
        raise _wrong("yes", "automatic_promotion_requires_nobody")
    if how.via and (how.staging or how.put or how.seen or not how.line):
        raise _wrong("via", "expected_only_a_line_and_no_deployment")
    if "coordination" in table and (how.staging or how.via or not all((how.put, how.seen, how.line))):
        raise _wrong("coordination", "requires_single_repository_line_put_seen")
    return how


def committed_guard(root: Path, revision: str) -> bool:
    if not calm_git.look(root, "ls-tree", "--name-only", revision, "--", ".harness.toml"):
        return False
    document = calm_git.look(root, "show", f"{revision}:.harness.toml")
    try:
        return tomllib.loads(document.decode()).get(SECTION, {}).get("coordination") == "required"
    except ValueError, AttributeError:
        raise _wrong("coordination", "cannot_confirm_committed_policy") from None


def unguarded_parent(root: Path, tip: str) -> str:
    old = _commit(root, tip + "^1")
    if old and calm_git.look(root, "ls-tree", "--name-only", old, "--", ".harness.toml"):
        before = tomllib.loads(calm_git.look(root, "show", f"{old}:.harness.toml").decode()).get(SECTION, {})
        if before.get("put") and "coordination" not in before:
            return old
    return ""


def guard_change(root: Path, old: str, new: str) -> Row:
    policy = ".harness.toml"
    error = Unseen("live_guard", "Only a reviewed addition of the coordination requirement can go first.")
    if len(calm_git.look(root, "rev-list", "--max-count=3", f"{old}..{new}").splitlines()) > 2:
        raise error
    changes = between(root, old, new)
    if new not in changes or changes[new].parents[:1] != [old] or len(changes) > 2:
        raise error
    reviewed = changes[new].parents[-1] if len(changes[new].parents) == 2 else new
    if reviewed not in changes or changes[reviewed].parents != [old] or set(changes) != {reviewed, new}:
        raise error
    if (
        calm_git.look(root, "diff", "--summary", old, new, "--")
        or calm_git.look(root, "diff", "--no-renames", "--numstat", old, new, "--").strip() != b"1\t0\t.harness.toml"
    ):
        raise error
    trees = calm_git.look(root, "rev-parse", *(f"{x}^{{tree}}" for x in (old, new, reviewed))).decode().split()
    if len(trees) != 3 or trees[1] != trees[2]:
        raise error
    prior, current = (calm_git.look(root, "show", f"{x}:{policy}") for x in (old, new))
    before, after = (tomllib.loads(x.decode()) for x in (prior, current))
    if "coordination" in before.get(SECTION, {}) or after.get(SECTION, {}).pop("coordination", None) != "required" or before != after:
        raise error
    return dict(old=old, new=new, reviewed=reviewed, trees=trees[:2], policies=[hashlib.sha256(x).hexdigest() for x in (prior, current)])


def previous_publishers(root: Path, tip: str, published: str) -> tuple[list[str], bool, int]:
    if calm_git.look(root, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise Unseen("live_history", "The complete release history is required.")
    history = calm_git.look(
        root,
        "--no-replace-objects",
        "log",
        "--full-history",
        "-m",
        "--no-renames",
        "--format=",
        "--raw",
        "--no-abbrev",
        *sorted({tip, published} - {""}),
        "--",
        ".harness.toml",
    )
    blobs = sorted({line.split()[3] for line in history.splitlines() if line.startswith(b":")} - {b"0" * 40})
    if not blobs:
        raise Unseen("live_history", "No committed project policy was found.")
    raw = calm_git.look(root, "cat-file", "--batch", data=b"\n".join(blobs) + b"\n")
    names = set[str]()
    offset = 0
    for blob in blobs:
        end = raw.index(b"\n", offset)
        identity, kind, size = raw[offset:end].split()
        if identity != blob or kind != b"blob":
            raise Unseen("live_history", "An earlier project policy is unreadable.")
        offset = end + 1 + int(size)
        table = tomllib.loads(raw[end + 1 : offset].decode()).get(SECTION, {})
        if table.get("put") and (table.get("on") or table.get("coordination") != "required"):
            names.add(table.get("on", ""))
        offset += 1
    return sorted(names - {""}), "" in names, len(blobs)


def coordinated(root: Path, *, repo: str = "") -> bool:
    if workspace_policy.load_section(root, SECTION).get("coordination") == "required":
        return True
    config = paths.resolve()
    repo = repo or own_changes.identity(root)
    private = config.config / "live"
    history = config.state / "live" / repo[:16]
    evidence = [private / f"{repo}.json"]
    evidence.extend(history / name for name in ("coordinated", "participation.json", "decision.json", "publishing.json", "result.json"))
    for file in evidence:
        try:
            file.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return committed_guard(root, "HEAD")


def changing_guard(folder: Path) -> bool:
    part = cast(Row, files.read_state(folder / "participation.json"))
    return bool(part.get("guard") and not part.get("active"))


def plan(root: Path) -> Plan:
    return read(workspace_policy.load_section(root, SECTION))


class Said(NamedTuple):
    code: int | None
    text: str
    last: str


def call(
    command: str,
    at: Path,
    more: Mapping[str, str],
    limit_s: float,
    log: Path,
    late: Callable[[], None] | None = None,
    *,
    leaves: bool = False,
    stop: Stop | None = None,
    starting: AbstractContextManager[None] | None = None,
) -> Said:
    began = time.monotonic()
    with log.open("ab") as out:
        start = out.tell()
        with starting or nullcontext():
            env = os.environ | {"PATH": f"{Path.home() / '.local/bin'}:{os.environ.get('PATH', '')}", **more}
            its = subprocess.Popen(
                ["/bin/sh", "-c", command], cwd=at, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True
            )
        if stop:
            stop.then(partial(_leave, its))
        code: int | None = None
        try:
            for until, then in ((LATE_S, late), (limit_s, None)):
                with suppress(subprocess.TimeoutExpired):
                    code = its.wait(max(0.0, min(until, limit_s) - (time.monotonic() - began)))
                    break
                if then and limit_s > until:
                    then()
        finally:
            if code is None or not leaves:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(its.pid, signal.SIGTERM if code is None else signal.SIGKILL)
            if code is None:
                with suppress(subprocess.TimeoutExpired):
                    its.wait(10)
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(its.pid, signal.SIGKILL)
                its.wait()
    with log.open("rb") as file:
        file.seek(start)
        text = file.read(2_000_000).decode(errors="replace")
    lines = [threads.one_line(line, 200) for line in text.splitlines() if line.strip()]
    return Said(code, text, lines[-1] if lines else "It has said nothing.")


def _leave(its: subprocess.Popen[bytes]) -> None:
    if its.poll() is None:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(its.pid, signal.SIGTERM)


def _commit(root: Path, name: str) -> str:
    with suppress(HarnessError):
        return calm_git.look(root, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}").decode().strip()
    return ""


def _in(root: Path, old: str, new: str) -> bool:
    one, other = _commit(root, old), _commit(root, new)
    return bool(one and other) and calm_git.look(root, "merge-base", one, other, missing=True).decode().strip() == one


class Seen(NamedTuple):
    places: dict[str, str]
    away: dict[str, str]

    @property
    def commit(self) -> str:
        counts = Counter(self.places.values())
        return max(counts, key=counts.__getitem__) if counts else ""


def places(root: Path, how: Plan, log: Path) -> Seen:
    if not how.seen:
        raise Unseen("live_no_seen", "`seen` is missing in [live].")
    said = call(how.seen, root, {}, SEEN_S, log)
    if said.code != 0:
        raise Unseen("live_not_seen", said.last)
    found, away = dict[str, str](), dict[str, str]()
    for line in filter(None, map(str.strip, said.text.splitlines())):
        if one := _PLACE.fullmatch(line):
            found[one[1]] = one[2]
        elif one := _AWAY.fullmatch(line):
            away[one[1]] = one[2] or "it doesn't answer"
        elif at := next(filter(None, (_commit(root, x) for x in _HEX.findall(line))), ""):
            found.setdefault("", at)
    if not found:
        raise Unseen("live_names_no_commit", f"`seen` names no commit: {said.last}")
    if names := [name for name in found if name]:
        full = who_has.commits_of(root, [found[name] for name in names])
        found.update({name: at for name, at in zip(names, full, strict=True) if at})
    return Seen(found, away)


def seen(root: Path) -> str:
    from harness_core import live_release, live_setup

    how = plan(root)
    if not live_setup.permitted(paths.resolve(), root, how):
        raise Unseen("live_setup", live_setup.WAIT)
    if how.staging or how.via:
        primary, index = live_release.member(root, how)
        project = live_release.Project(Go(primary, ""))
        full, _, status, _ = project.seen("production")
        live_release.require(status == "ok", "Production is not confirmed.")
        return full.commits[index]
    folder = store(paths.resolve(), root).parent
    log = folder / f"asked-{token_hex(3)}.log"
    try:
        return places(root, plan(root), log).commit
    finally:
        log.unlink(missing_ok=True)


def store(config: paths.HarnessPaths, root: Path) -> Path:
    return _store(config, own_changes.identity(root))


def _store(config: paths.HarnessPaths, repo: str) -> Path:
    name = repo[:16]
    if not name:
        raise HarnessError("live_no_repository")
    return files.ensure_private_dir(config.ensure_state_dir(config.state) / "live" / name, base=config.state) / "runs.json"


def runs(config: paths.HarnessPaths, root: Path) -> list[Run]:
    kept = cast(Row, files.read_state(store(config, root), default={"runs": []}))
    known = {*Run.__dataclass_fields__}
    all_ = [Run(**{k: v for k, v in one.items() if k in known}) for one in kept["runs"]]
    if one := _current(all_):
        _outstanding(one, one.places)
    return all_


def _current(all_: Sequence[Run]) -> Run | None:
    last = next((one for one in reversed(all_) if one.state in (LIVE, BACK, NO_WAY)), None)
    return last if last and last.state == LIVE else None


def _status_runs(all_: Sequence[Run]) -> tuple[Run | None, Run | None]:
    current = _current(all_)
    going = next((one for one in reversed(all_) if one is current or one.state in OPEN), None)
    return current, None if going is current else going


def _outstanding(one: Run, places: Mapping[str, str]) -> None:
    left, changed = set(one.outstanding), set(one.diverged)
    for name, at in places.items():
        if at == one.new:
            left.discard(name)
        elif name:
            left.add(name)
            expected = _installed(one, name)
            if (expected and expected != one.new and at != expected) or at not in (one.old, one.was.get(name), expected):
                changed.add(name)
    one.outstanding, one.diverged = sorted(left), sorted(changed)
    if one.state in (WATCHED, LIVE) and (not one.why or one.why.startswith("It isn't on ")):
        one.why = f"It isn't on {', '.join(one.outstanding)} yet." if left else ""


def _sees(one: Run, now: Seen) -> None:
    one.places, one.away = now.places, now.away
    one.had = sorted({*one.had} | {name for name, at in now.places.items() if at == one.new})
    if one.state == LIVE or one.new in now.places.values():
        _outstanding(one, now.places)


def _observe(
    config: paths.HarnessPaths, root: Path, how: Plan, one: Run, now: Seen, *, locked: bool = False, going: Run | None = None, covered: Collection[str] = ()
) -> None:
    if covered:
        now = Seen({name: at for name, at in now.places.items() if name not in covered}, now.away)
    if not now.places:
        return
    before = replace(one)
    if how.put == _RELEASE_PUT:
        one.missed = [name for name in one.missed if name not in now.places]
    _sees(one, now)
    if covered:
        one.places.update((name, before.places[name]) for name in covered if name in before.places)
        one.away = now.away | {name: before.away[name] for name in covered if name in before.away}
    if (before.outstanding, before.diverged, before.had, before.missed) == (one.outstanding, one.diverged, one.had, one.missed):
        return
    if locked:
        _keep(config, root, one)
    elif mine(config, how):
        try:
            with files.exclusive_lock(store(config, root).with_name("one.lock"), timeout_s=0):
                if _status_runs(runs(config, root)) == (before, going):
                    _keep(config, root, one)
        except HarnessError as exc:
            if exc.code not in ("state_lock_busy", "state_lock_reentrant"):
                raise


@contextmanager
def _changing(config: paths.HarnessPaths, root: Path) -> Generator[list[Run]]:
    file = store(config, root)
    with files.exclusive_lock(file.with_name("runs.lock")):
        yield (all_ := runs(config, root))
        files.atomic_write(file, json.dumps({"runs": [asdict(x) for x in all_[-KEPT:]]}).encode())


def _keep(config: paths.HarnessPaths, root: Path, one: Run, *, new: bool = False) -> bool:
    with _changing(config, root) as all_:
        at = next((n for n, x in enumerate(all_) if x.id == one.id), len(all_))
        if there := new or at < len(all_):
            all_[at : at + 1] = [one]
    return there


class Ready(NamedTuple):
    commit: str = ""
    behind: int = 0
    waits: tuple[str, ...] = ()
    commits: tuple[str, ...] = ()


class _Commit(NamedTuple):
    parents: list[str]
    title: str
    text: str
    files: list[str]
    at: int


def between(root: Path, old: str, new: str) -> dict[str, _Commit]:
    asked = calm_git.look(
        root, "log", "--topo-order", "--reverse", "--remerge-diff", "--name-only", "--format=%x01%H%x00%P%x00%ct%x00%s%x00%B%x02", f"{old}..{new}", "--"
    )
    found = dict[str, _Commit]()
    for part in asked.decode(errors="replace").split("\1")[1:]:
        head, _, its = part.partition("\2")
        id_, parents, at, title, text = head.split("\0", 4)
        found[id_] = _Commit(parents.split(), title, text, [*filter(None, its.splitlines())], int(at))
    for id_, one in found.items():
        if len(one.parents) > 2:
            its = calm_git.look(root, "diff-tree", "-r", "-m", "--name-only", "--no-commit-id", id_)
            one.files[:] = dict.fromkeys(filter(None, its.decode(errors="replace").splitlines()))
    return found


def titled(its: Mapping[str, _Commit]) -> str:
    some = [x for x in its.values() if len(x.parents) < 2] or [*its.values()]
    return max(reversed(some), key=lambda x: x.at).title if some else ""


def _aside(how: Plan, file: str) -> bool:
    return any(fnmatchcase(file, f"{one}*" if one.endswith("/") else one) for one in how.aside)


def _line(root: Path, how: Plan) -> str:
    return _commit(root, how.line or f"refs/remotes/{who_has.published(root)}")


def _local_line(how: Plan) -> bool:
    return bool(how.line and not how.line.startswith(REMOTE) and not how.staging and not how.via)


def automatic_base(root: Path) -> str:
    if os.environ.get("HARNESS_LIVE_JOB"):
        return ""
    if base := os.environ.get("HARNESS_LIVE_AUTO"):
        return base
    return os.environ.get("LIVE", "") if os.environ.get("HARNESS_LIVE_BATCH") and _local_line(plan(root)) else ""


def _held(its: landing.Said, commits: Collection[str]) -> dict[str, str]:
    world = its.world
    if world.trouble:
        return dict.fromkeys(commits, world.trouble)
    units = {a.unit for a in world.asks if a.kind == desk.DONT and world.open(a)}
    held = dict[str, str]()

    def check(tip: str, unit: str, *sources: Address) -> None:
        if tip not in commits:
            return
        if unit in units:
            held[tip] = f"{unit} has an open objection."
        for source in sources:
            machine = world.now(source)[0]
            if machine not in ("", desk.PART) and (world.machines.get(machine, "unknown") or machine in world.unread or machine in its.silent):
                held.setdefault(tip, f"The desk for {unit} is out of date.")

    for line in world.lines:
        if line.ready:
            check(line.tip, line.unit, line.sender, line.lead)
    for word in its.words:
        sources = (word.order.writer, word.order.lead) if word.order else (word.who,)
        for key in word.ids:
            check(key.rpartition("..")[2], word.unit, *sources)
    return held


def check_objections(config: paths.HarnessPaths, root: Path, old: str, new: str) -> None:
    from harness_core import landing

    try:
        commits = set(calm_git.look(root, "rev-list", f"{old}..{new}", "--").decode().split())
        its = landing.said(config.state, time.time(), commits)
        held = _held(its, commits)
    except readings.broken() as exc:
        raise Held("the desk could not be checked.") from exc
    if held:
        raise Held(next(iter(held.values())))


def _mended(bad: Run, since: Mapping[str, _Commit], all_: Collection[str]) -> bool:
    from harness_core import older_git

    back = tuple({name for one in since.values() for name in older_git.reverts(one.text)})
    return any(bad.key in _MENDS.findall(one.text) for one in since.values()) or any(one.startswith(back) for one in all_)


def ready(
    config: paths.HarnessPaths,
    root: Path,
    how: Plan,
    old: str,
    now: float,
    by_hand: bool = False,
    tip: str = "",
    *,
    facts: landing.Said | None = None,
    guard: str = "",
) -> Ready:
    tip = tip or _line(root, how)
    if not old or not tip or old == tip:
        return Ready()
    if not _commit(root, old):
        return Ready(waits=(f"What is live, {old[:9]}, isn't in this repository. Fetch it first.",))
    if not _in(root, old, tip):
        return Ready(waits=(f"What is live, {old[:9]}, isn't on the main line, so a new version would take something back.",))
    since = between(root, old, tip)
    said, its = _said(config, root, old, since, now, tip, how, facts)
    held = _held(its, since) if not by_hand and _local_line(how) and not coordinated(root) else {}
    if guard and (by_hand or guard not in said or said[guard].state != who_read.YES or not said[guard].words):
        raise Unseen("live_guard", "The exact guard change needs a positive independent reading.")
    taken = by_hand or how.read == LANDED
    waits, good = dict[str, None](), set[str]()
    for id_, one in since.items():
        state = said[id_].state if id_ in said else who_read.NOBODY
        name = f"{id_[:9]} {threads.one_line(one.title, 70)}"
        if id_ in held:
            waits[f"{name}: {_HELD}{held[id_]}"] = None
        elif state == who_read.NO:
            waits[f"{name}: a reader has said no."] = None
        elif state == who_read.LOOK and not by_hand:
            waits[f"{name}: a reader has said no, and another one yes. `harness live go` sends it all the same."] = None
        elif state == who_read.NOBODY and not taken and not needs_nobody(how, one):
            waits[f"{name}: no reader yet." + (" Another machine has not been heard for a while." if its.silent else "")] = None
        else:
            good.add(id_)
    prior = [x for x in said.keys() - since.keys() if said[x].state == who_read.NO or not by_hand and said[x].state == who_read.LOOK]
    for x in prior:
        waits[f"{x[:9]} {threads.one_line(said[x].title, 70)}: a reader has said no."] = None
    commit = "" if prior else _newest(tip, since, good)
    if commit and commit != tip:
        commit = ready(config, root, how, old, now, by_hand, commit).commit
    if commit and commit != tip and (whole := next((x for x in ("put", "check") if getattr(how, x) and not names_commit(getattr(how, x))), "")):
        waits[f"`{whole}` doesn't say $COMMIT, so it means all that is on the main line, and that isn't ready as a whole."] = None
        commit = ""
    if not by_hand and (last := _barred(config, root, old, commit or tip, since)):
        what = "is worse and still live" if last.new == old else "went back, and it is in what comes next"
        waits = {f"{last.new[:9]} {what}. That goes on with a commit that says `Mends: {last.key}` or takes it back, or by hand.": None} | waits
        commit = ""
    if not guard and commit == tip and all(_aside(how, file) for x in _under(commit, since) for file in since[x].files):
        waits["Nobody would notice anything of it, so it goes along with the next version."] = None
        commit = ""
    return Ready(commit, len(since), tuple(waits), tuple(since))


def _said(
    config: paths.HarnessPaths, root: Path, old: str, since: Mapping[str, _Commit], now: float, tip: str, how: Plan, facts: landing.Said | None = None
) -> tuple[dict[str, who_read.Answer], landing.Said]:
    from harness_core import landing

    its = facts or landing.said(config.state, now, since)
    direct = set(calm_git.look(root, "rev-list", "--first-parent", f"{old}..{tip}", how.line, "--").decode().split()) if how.line else set[str]()
    words = its.verdicts(direct) if how.line else its.words
    answers = who_read.answers(config.state, root, [*since], [old], words, now, lets_in=True, answered=its.reads.answered())
    if how.line and not how.line.startswith(REMOTE):
        lands = landing.Lands(config, root)
        joined(lands, its, tip, since, answers)
    return answers, its


def joined(lands: landing.Lands, its: landing.Said, tip: str, since: Mapping[str, _Commit], answers: dict[str, who_read.Answer]) -> None:
    pieces = lands.joins(tip)
    answers |= lands.refused(its, tip, pieces)
    removed = {x for piece in pieces if piece.back for x in piece.commits if x in since}
    for join in removed:
        for x in _under(join, since) - _under(since[join].parents[0], since):
            answers[x] = who_read.Answer(who_read.YES, "taken off", [])
    returned = {x.tip for x in pieces if x.commit in lands.checked and (read := its.reads.of(x.tip)) and read.state == readings.FIX}
    for x in (lands.checked | returned) & answers.keys():
        if answers[x].state == who_read.NOBODY:
            answers[x] = who_read.Answer(who_read.YES, "checked reversal", [])


def _owed(how: Plan, all_: Sequence[Run]) -> list[tuple[Run, str]]:
    found = list[tuple[Run, str]]()
    for one in reversed(all_):
        command = {LIVE: how.put, BACK: how.back}.get(one.state, "")
        if "PLACE" in command:
            names = one.missed
            if command == _RELEASE_PUT and one.state == LIVE:
                if one is not _current(all_):
                    break
                names = [*names, *one.outstanding]
            found += [(one, place) for place in dict.fromkeys(names)]
        if one.state in (LIVE, NO_WAY):
            break
    return found


def _late(config: paths.HarnessPaths, one: Run) -> set[str]:
    last = config.state / "releases" / "last.json"
    try:
        if not one.at or last.stat().st_mtime < one.at:
            return set()
        receipt = cast(Row, files.read_state(last))
        if receipt["commit"] != one.new or receipt["was"] != one.old:
            return set()
        if not any(result["has"] == one.new and result["word"] in ("took it", "has it") for result in receipt["said"].values()):
            return set()
        return {
            name
            for name, result in receipt["said"].items()
            if result["word"] in ("late", "away") and result["has"] == "" and type(result["bad"]) is list and result["bad"] and result["steps"] == []
        }
    except OSError, HarnessError, AttributeError, KeyError, TypeError:
        return set()


def _interrupted_wait(config: paths.HarnessPaths, how: Plan, one: Run, outstanding: Collection[str], *, notice: bool = False) -> str:
    if how.put != _RELEASE_PUT or one.why != _INTERRUPTED_LIVE or not outstanding:
        return ""
    late = _late(config, one)
    unconfirmed = [name for name in outstanding if name not in late]
    if not one.seen_at:
        blocked = outstanding
        missing = "a completed observation"
        if len(unconfirmed) == len(outstanding):
            missing += " and a matching late receipt"
    elif unconfirmed:
        blocked = unconfirmed
        missing = "a matching late receipt"
    else:
        return ""
    mixed = 0 < len(unconfirmed) < len(outstanding)
    names = ", ".join(blocked)
    if notice:
        count = f"{len(blocked)} place{'s' if len(blocked) != 1 else ''}"
        pointer = " (see `harness live`)"
        if mixed:
            names = min(names, count, key=len) + pointer
            if not one.seen_at:
                missing += " and some late receipts"
        elif len(names) > len(count + pointer):
            names = count + pointer
    message = (
        f"Interrupted release {one.new[:9]}. No automatic retry for {names}. Missing {missing}. "
        "The authorized lead should check the approved release, holds, transfers, health and installed versions."
    )
    if mixed and not notice:
        if one.seen_at:
            message += f" Still waiting for {', '.join(name for name in outstanding if name in late)}."
        else:
            message += f" No matching late receipt for {', '.join(unconfirmed)}."
    return message


def _policy(root: Path, how: Plan) -> str:
    return hashlib.sha256(json.dumps([own_changes.identity(root), how]).encode()).hexdigest()


def _installed(one: Run, place: str) -> str:
    with suppress(AttributeError, TypeError, ValueError):
        if (
            (record := one.installations.get(place))
            and len(record) == 3
            and all(re.fullmatch(rf"[a-f0-9]{{{n}}}", s) for s, n in zip(record, (40, 64, 32), strict=True))
        ):
            return record[0]
    return ""


def _completed(one: Run) -> bool:
    return (
        one.state == LIVE
        and bool(one.batch and one.policy and one.had and (not one.retry_at or one.attempts))
        and 0 < one.at <= one.seen_at <= one.ended <= one.since
        and not one.unsure
        and not one.yes
        and not one.decision
        and not any(x.startswith(_WENT) for x in one.notes)
    )


def _record_delivery(config: paths.HarnessPaths, root: Path, one: Run) -> None:
    try:
        receipt = cast(Row, files.read_state(config.state / "releases" / "last.json"))
        if receipt.get("batch") != one.batch or (receipt["was"], receipt["commit"]) != (one.old, one.new) or receipt.get("trouble"):
            return
        prior = _current(runs(config, root))
        if prior and _completed(prior) and prior.new == one.old and prior.policy == one.policy and prior.batch == receipt.get("previous"):
            one.previous = prior.batch
        records: dict[str, list[str]] = {}
        excluded = set(receipt.get("excluded", ()))
        had, diverged = (set(prior.had), set(prior.diverged)) if prior else (set[str](), set[str]())
        for name, result in receipt["said"].items():
            target = result["target"]
            if result["word"] == "took it" and result["has"] == one.new and result["bad"] == [] and result.get("stamp"):
                records[name] = [one.new, target, result["stamp"]]
            elif (
                prior
                and one.previous
                and result.get("unsent") is True
                and result["word"] == "away"
                and result["has"] == ""
                and result["bad"]
                and result["steps"] == []
                and (base := _installed(prior, name))
                and name not in prior.attempts
                and name not in excluded
                and name not in diverged
                and (name in had) == (base == prior.new)
                and prior.installations[name][1] == target
                and one.was.get(name, base) == base
            ):
                records[name] = prior.installations[name]
        one.installations = records
    except OSError, HarnessError, AttributeError, KeyError, TypeError, ValueError:
        return


class CatchUp(NamedTuple):
    batch: str
    target: str
    stamp: str
    skipped: tuple[str, ...]


def catch_up(root: Path, how: Plan, all_: Sequence[Run], place: str, expected: str, after: str = "") -> CatchUp | None:
    if not all_:
        return None
    latest = all_[-1]
    if not expected or expected in (latest.old, latest.new) or _installed(latest, place) != expected:
        return None
    if latest.attempts.get(place, "") != after:
        return None
    record = latest.installations[place]
    batch, revision = latest.batch, latest.new
    seen = set[str]()
    before = time.time()
    skipped = list[str]()
    for one in reversed(all_):
        if (
            not _completed(one)
            or one.batch != batch
            or one.new != revision
            or one.policy != latest.policy
            or one.ended > before
            or _installed(one, place) != expected
            or one.batch in seen
            or one.new in seen
            or one.installations.get(place) != record
            or place in one.diverged
            or (one is not latest and place in one.attempts)
            or one.places.get(place, expected) != expected
        ):
            return None
        if revision == expected:
            if place not in one.had or place in one.outstanding or place in one.missed or len(skipped) < 2 or latest.policy != _policy(root, how):
                return None
            return CatchUp(latest.batch, record[1], record[2], tuple(skipped))
        if place in one.had or one.was.get(place, expected) != expected or not one.previous:
            return None
        seen.update((batch, revision))
        before = one.seen_at
        skipped.append(revision)
        batch, revision = one.previous, one.old
    return None


def may_retry(config: paths.HarnessPaths, root: Path, old: str, new: str, place: str, *, proof: CatchUp | None = None, after: str = "") -> bool:
    from harness_core import landing, live_setup

    how = plan(root)
    if (how.put, how.seen, how.look) != (_RELEASE_PUT, "harness release seen", "harness release look") or how.staging:
        return False
    if not (all_ := runs(config, root)) or (one := all_[-1]).state != LIVE or one.new != new:
        return False
    if proof:
        if catch_up(root, how, all_, place, old, after) != proof or one.places.get(place) != old or place in one.away:
            return False
    elif one.old != old:
        return False
    if not one.seen_at or how.yes != NOBODY or not mine(config, how) or _line(root, how) != new or _commit(root, "refs/remotes/origin/main") != new:
        return False
    if place not in one.outstanding or place in one.had or not one.was or one.was.get(place, old) != old or place not in _late(config, one):
        return False
    if place in one.diverged or any(note.startswith(_WENT) for note in one.notes):
        return False
    who_read.hears(config.state, now := time.time())
    found = ready(config, root, how, old, now)
    if found.commit != new:
        return False
    if proof:
        line = calm_git.look(root, "rev-list", "--first-parent", f"{old}..{new}", "--").decode().split()
        missed = set(proof.skipped)
        if tuple(x for x in line if x in missed) != proof.skipped or not line or _commit(root, f"{line[-1]}^") != old:
            return False
    facts = landing.said(config.state, now, found.commits)
    world = facts.world
    commits = set(found.commits)
    lines = [x for x in world.lines if x.ready and x.tip in commits]
    if not live_setup.permitted(config, root, how, world) or landing.Lands(config, root).held(facts, landing.Piece(new, lines)):
        return False
    units = {w.unit for w in facts.words if any(x.rpartition("..")[2] in commits for x in w.ids)}
    lead = world.now((desk.PART, own_changes.identity(root)))
    return not any(
        ask.kind == desk.DONT
        and world.open(ask)
        and (ask.unit in units or ask.unit == "LIVE" and (not desk.is_thread(lead) or lead in (world.now(ask.sender), world.now(ask.lead))))
        for ask in world.asks
    )


def _barred(config: paths.HarnessPaths, root: Path, old: str, commit: str, since: Mapping[str, _Commit]) -> Run | None:
    settled = False
    for last in reversed(runs(config, root)):
        settled |= last.new == old and last.state == LIVE
        if last.new == old and last.state == NO_WAY and not settled:
            new = {x: since[x] for x in _under(commit, since)}
            return None if _mended(last, new, between(root, last.old, last.new)) else last
        if last.new in since and last.state in (BACK, NO_WAY):
            inside, its = _under(commit, since), _under(last.new, since)
            return last if last.new in inside and not _mended(last, {x: since[x] for x in inside - its}, its) else None
    return None


def coming(config: paths.HarnessPaths, root: Path, how: Plan, now: float) -> Run | None:
    all_ = runs(config, root)
    last = next((x for x in reversed(all_) if x.state == WATCHED), None)
    if not last or any(x.state == ASKS for x in all_):
        return None
    commit = ready(config, root, how, last.new, now).commit
    if not commit or _tried(all_, commit) or any(x.state in NEXT and (x.old, x.new) == (last.new, commit) for x in all_):
        return None
    return _run(root, last.new, commit, now)


def _run(root: Path, old: str, new: str, now: float) -> Run:
    its = between(root, old, new)
    return Run(token_hex(3), old, new, now, title=threads.one_line(titled(its), 100), commits=len(its))


def _tried(all_: Sequence[Run], commit: str) -> Run | None:
    last = next((x for x in reversed(all_) if x.state != ASKS), None)
    return last if last and last.new == commit and last.state == NOT_OUT and not last.why.startswith((_REFUSED, _HELD)) else None


def needs_nobody(how: Plan, one: _Commit) -> bool:
    return all(Path(file).suffix in _LOOKS_ONLY or _aside(how, file) for file in one.files)


def _under(tip: str, since: Mapping[str, _Commit]) -> set[str]:
    found, todo = set[str](), [tip]
    while todo:
        if (one := todo.pop()) in since and one not in found:
            found.add(one)
            todo += since[one].parents
    return found


def _newest(tip: str, since: Mapping[str, _Commit], good: Collection[str]) -> str:
    line, at = list[str](), tip
    while at in since:
        line.append(at)
        at = next(iter(since[at].parents), "")
    last, below = "", set[str]()
    for one in reversed(line):
        todo = [one]
        while todo:
            if (x := todo.pop()) in since and x not in below:
                if x not in good:
                    return last
                below.add(x)
                todo += since[x].parents
        last = one
    return last


def _there(command: str, at: Path) -> bool:
    word = next((x for x in command.split() if not re.fullmatch(r"\w+=\S*", x)), "")
    if "/" in word and not word.startswith(("/", "~", "$", '"', "'")):
        return (at / word).exists()
    asked = subprocess.run(
        ["/bin/sh", "-c", f"command -v {word}"],
        cwd=at,
        capture_output=True,
        timeout=QUICK_S,
        env=os.environ | {"PATH": f"{Path.home() / '.local/bin'}:{os.environ.get('PATH', '')}"},
    )
    return asked.returncode == 0


def first(root: Path, how: Plan, old: str, new: str, log: Path, *, source_only: bool = False) -> list[str]:
    wrong = list[str]()
    for name in () if source_only or how.via else ("put", "seen", "back", "check"):
        command = getattr(how, name)
        if not command and name in ("put", "seen"):
            wrong.append(f"`{name}` is missing in [live].")
        elif command and not _there(command, root):
            wrong.append(f"`{name}` calls a program that isn't there: {threads.one_line(command, 80)}")
    if tools := _tools(root, how, new):
        env = {"COMMIT": new, "LIVE": old}
        if says := _says_no(root, new, tools, env, log):
            before = _says_no(root, old, {name: tools[name] for name in says}, env, log)
            wrong += [f"The {name} says no: {said}" for name, said in says.items() if name not in before]
    if _public(root):
        said = call(f"{shlex.quote(sys.executable)} -m harness_cli leak scan --range {old}..{new}", root, {}, QUICK_S, log)
        if _ended("leak scan", said) != 0:
            wrong.append(f"The leak scan says no: {said.last}")
    return wrong


def _tools(root: Path, how: Plan, commit: str) -> dict[str, str]:
    there = calm_git.look(root, "ls-tree", "--name-only", commit, "--", "ruff.toml", ".ruff.toml", "pyproject.toml", "uv.lock").decode().split()
    tools = dict[str, str]()
    if {"ruff.toml", ".ruff.toml"} & {*there} or "pyproject.toml" in there and b"[tool.ruff" in calm_git.look(root, "show", f"{commit}:pyproject.toml"):
        its = root / ".venv/bin/ruff"
        if ruff := str(its) if its.is_file() else shutil.which("ruff"):
            ruff = shlex.quote(ruff)
            tools |= {"layout": f"{ruff} format --no-cache --check .", "lint": f"{ruff} check --no-cache ."}
    if "uv.lock" in there and shutil.which("uv"):
        tools["lock file"] = "uv lock --check"
    if how.quick:
        tools["quick look of the project"] = how.quick
    return tools


def _says_no(root: Path, commit: str, tools: Mapping[str, str], env: Mapping[str, str], log: Path) -> dict[str, str]:
    with _files_of(root, commit) as at:
        all_ = {name: call(command, at, env, QUICK_S, log) for name, command in tools.items()}
    return {name: _first_said(said) for name, said in all_.items() if _ended(name, said) != 0}


def _ended(name: str, said: Said) -> int:
    if said.code is None:
        raise Unseen("live_late", f"the {name} came to no end")
    return said.code


def _public(root: Path) -> bool:
    its = Repository.at(root)
    return its.strict() or bool((state := registration.load(its)) and state.strict)


def _first_said(said: Said) -> str:
    lines = [threads.one_line(x, 160) for x in said.text.splitlines() if x.strip()]
    return " … ".join(dict.fromkeys([*lines[:1], *lines[-1:]])) or said.last


class _files_of:
    def __init__(self, root: Path, commit: str) -> None:
        self.root, self.commit = root, commit

    def __enter__(self) -> Path:
        config = paths.resolve()
        base = files.ensure_private_dir(config.ensure_state_dir(config.state) / "live" / "files", base=config.state)
        for one in base.iterdir():
            if time.time() - one.stat().st_mtime > 6 * 3600:
                shutil.rmtree(one, ignore_errors=True)
        self.at = base / token_hex(6)
        try:
            tree = content.tree_of(self.root, self.commit)
            with content.pack(self.root, tree) as packed:
                assert packed.stdout
                content.unpack(packed.stdout, self.at, tree)
        except BaseException:
            self.__exit__()
            raise
        return self.at

    def __exit__(self, *_: object) -> None:
        shutil.rmtree(self.at, ignore_errors=True)


class Look(NamedTuple):
    bad: dict[str, str]
    steps: list[str] = []
    unsure: str = ""


def _looks(root: Path, how: Plan, one: Run, log: Path) -> Look:
    if not how.look:
        return Look({})
    said = call(how.look, root, {"COMMIT": one.new, "LIVE": one.old}, LOOK_S, log)
    if said.code not in (0, 1):
        what = "took too long" if said.code is None else f"ended with {said.code}"
        return Look({}, unsure=f"`look` {what}: {said.last}")
    lines = [threads.one_line(x, 240) for x in said.text.splitlines() if x.strip()]
    steps = [_STEP.sub(r"\1", x) for x in lines if _STEP.match(x)]
    bad = [x for x in lines if not _STEP.match(x)] if said.code else []
    if said.code and not lines:
        bad = ["`look` says no."]
    return Look({re.sub(r"\d+", "#", x): x for x in bad}, steps)


def _healthy(before: Look, one: Run, place: str) -> bool:
    return not (before.unsure or before.bad.keys() - set(one.known) or any(x.startswith(f"{place}: ") or ": " not in x for x in before.steps))


def still_healthy(config: paths.HarnessPaths, root: Path, how: Plan, one: Run, place: str) -> bool:
    log = store(config, root).with_name(f"{one.id}.log")
    if not _healthy(_looks(root, how, one, log), one, place):
        return False
    now = places(root, how, log)
    return now == Seen(one.places, one.away) and one.new in now.places.values()


def _where(places: Mapping[str, str]) -> str:
    by = {at: [name for name, its in places.items() if its == at and name] for at in places.values()}
    return " and ".join(f"{at[:9]} is live now" + f" on {', '.join(names)}" * bool(names) for at, names in by.items())


def _of_place(sign: str, all_: Collection[str]) -> str:
    name = sign.partition(":")[0].strip()
    return name if name in all_ else ""


class Go:
    def __init__(self, root: Path, by: str, *, by_hand: bool = False, unseen: bool = False) -> None:
        self.config, self.root = paths.resolve(), root
        self.by, self.by_hand, self.unseen = by, by_hand, unseen
        self.how = plan(root)
        self.folder = store(self.config, root).parent
        self.sleep: Callable[[float], None] = time.sleep
        self.clock: Callable[[], float] = time.monotonic
        self.now: Seen | None = None
        self.returning: tuple[Run, str, Look] | None = None
        self.stop = Stop()
        self.started = False
        self.job: live_route.Job | None = None

    def all(self) -> list[Run]:
        from harness_core import live_setup

        self.started = False
        if self.how.staging or self.how.via:
            raise Unseen("live_staging", "Use the complete release at its staging repository.")
        if not live_setup.permitted(self.config, self.root, self.how):
            raise Unseen("live_setup", live_setup.WAIT)
        if self.job or coordinated(self.root):
            if not self.job or self.by_hand or self.unseen:
                raise Unseen("live_route", "A verified project release request is required.")
            prior = next((x for x in reversed(runs(self.config, self.root)) if x.state == ASKS), None)
            if prior and not prior.yes and prior.new == self.job.project.tip:
                _hears(self.config, self.root, desk.world(self.config.state, threads.machine()), prior)
            self.started = True
            return [one] if (one := self.one()) else []
        done = list[Run]()
        try:
            with files.exclusive_lock(self.folder / "one.lock", timeout_s=0):
                if coordinated(self.root):
                    raise Unseen("live_route", "A project release was prepared while this command was starting.")
                self.started = True
                self._broken_off()
                while one := self.one():
                    done.append(one)
                    if one.state != LIVE or stays.touched():
                        break
                    self.by_hand = self.unseen = False
                if not done and self.now:
                    self._come_back(self.now)
            if self.returning:
                self._catch_up(*self.returning)
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise
        return done

    def follow(self, receipt: Row) -> Run:
        current = _current(runs(self.config, self.root))
        if not self.job or not current or (current.id, current.old, current.new) != (receipt["id"], receipt["old"], receipt["new"]):
            raise Unseen("live_wait", "The recorded executor must confirm the earlier release before following up.")
        now = self._now_live(current)
        if not now or current.new not in now.places.values():
            raise Unseen("live_wait", "Cannot confirm the running release for follow-up.")
        self.job.allow(current.old, current.id, "start")
        _observe(self.config, self.root, self.how, current, now, locked=True)
        if not self._later(time.time()):
            self._come_back(now)
            if self.returning:
                self._catch_up(*self.returning)
        return next(one for one in reversed(runs(self.config, self.root)) if one.id == current.id)

    def _broken_off(self) -> None:
        for one in runs(self.config, self.root):
            if one.state in OPEN - {ASKS}:
                one.batch, one.installations = "", {}
                now = self._now_live(one)
                there = now and one.new in now.places.values()
                if now and there:
                    _sees(one, now)
                one.why = _INTERRUPTED_LIVE if there else "It broke off in the middle, and it doesn't run."
                self._end(one, LIVE if there else NOT_OUT)
                self._drops()
                message = _interrupted_wait(self.config, self.how, one, one.outstanding, notice=True)
                if not message:
                    observed = "The version was seen." if there else "The installation could not be confirmed."
                    message = f"Release interrupted. {observed} Check `harness live` and the health of each installation."
                self._says(one, message)

    def _keeps(self, one: Run, state: str = "") -> bool:
        new = not one.since
        if new or state not in ("", one.state):
            one.state, one.does, one.since = state or one.state, "", time.time()
        return _keep(self.config, self.root, one, new=new)

    def _does(self, one: Run, what: str) -> None:
        if what.partition(" (")[0] != one.does.partition(" (")[0]:
            one.since = time.time()
        if what != one.does:
            one.does = what
            self._keeps(one)

    def _end(self, one: Run, state: str) -> bool:
        one.ended = time.time()
        return self._keeps(one, state)

    def _log(self, one: Run) -> Path:
        return self.folder / f"{one.id}.log"

    def _now_live(self, one: Run) -> Seen | None:
        with suppress(HarnessError):
            return places(self.root, self.how, self._log(one))
        return None

    def ahead(self) -> Run | None:
        self.started = False
        try:
            with files.exclusive_lock(self.folder / _NEXT_LOCK, timeout_s=0):
                if changing_guard(self.folder):
                    return None
                self.started = True
                if not (one := coming(self.config, self.root, self.how, time.time())):
                    return None
                one.by = self.by
                self._keeps(one, AHEAD)
                with self._while_it_counts(one):
                    wrong = self._wrong(one)
                if wrong:
                    return self._stays(one, wrong)
                return one if self._keeps(one, FOLLOWS) else None
        except HarnessError as exc:
            if exc.code != "state_lock_busy":
                raise
        return None

    @contextmanager
    def _while_it_counts(self, one: Run) -> Generator[None]:
        over = threading.Event()

        def looks() -> None:
            while not over.wait(COUNTS_S):
                if not any(x.id == one.id for x in runs(self.config, self.root)):
                    self.stop.set()
                    return

        beside = threading.Thread(target=looks, daemon=True)
        beside.start()
        try:
            yield
        finally:
            over.set()
            beside.join()

    def _follows(self, live: str) -> list[Run]:

        def those() -> list[Run]:
            return [x for x in runs(self.config, self.root) if x.state in NEXT and x.old == live]

        if (its := those()) and all(x.state == AHEAD for x in its):
            with suppress(HarnessError), files.exclusive_lock(self.folder / _NEXT_LOCK, timeout_s=self.how.limit_s):
                pass
        return [x for x in those() if x.state == FOLLOWS]

    def _drops(self, but: Run | None = None) -> None:
        if any(x.state in NEXT for x in runs(self.config, self.root)):
            with _changing(self.config, self.root) as all_:
                all_[:] = [x for x in all_ if x.state not in NEXT or but and x.id == but.id]

    def one(self) -> Run | None:
        all_ = runs(self.config, self.root)
        asked = next((x for x in reversed(all_) if x.state == ASKS), None)
        log = self.folder / "seen.log"
        log.unlink(missing_ok=True)
        try:
            old = places(self.root, self.how, log)
        except Unseen as exc:
            who_hears.matter(
                self.config.state,
                f"live.seen.{self.folder.name}",
                "LIVE",
                f"Nobody can see what is live in {self.root.name}, so nothing goes out: {exc.said}",
                folder=self.root,
            )
            raise
        who_hears.matter(self.config.state, f"live.seen.{self.folder.name}", "", "")
        self.now, now = old, time.time()
        current = _current(all_)
        if current:
            _observe(self.config, self.root, self.how, current, old, locked=True)
        if self._later(now):
            self.now = None
            return None
        if (
            current
            and current.installations
            and self.how.put == _RELEASE_PUT
            and not self.by_hand
            and not asked
            and not any(x.state in NEXT for x in all_)
            and not (self.job and self.job.project.guard)
            and _line(self.root, self.how) == current.new
        ):
            return None
        follows = self._follows(old.commit)
        found = self.job.check(old) if self.job else ready(self.config, self.root, self.how, old.commit, now, self.by_hand)
        if asked and not self.by_hand and self._still(asked, found):
            found = found._replace(commit=asked.new)
        its = {found.commit} if self.by_hand or not found.commit else {*between(self.root, old.commit, found.commit)}
        ahead = next((x for x in reversed(follows) if x.new in its), None)
        self._drops(ahead)
        if ahead and ahead.new != found.commit:
            found = found._replace(commit=ahead.new)
            (self.folder / _LOOKED).unlink(missing_ok=True)
        if not found.commit:
            return None
        if self.job and found.commit != self.job.project.tip:
            raise Unseen("live_candidate", "The prepared candidate changed.")
        if current and found.commit == current.new and (current.new in old.places.values() or self.how.put == _RELEASE_PUT):
            return None
        if asked and asked.new != found.commit:
            asked.why = f"{found.commit[:9]} goes in its place."
            self._end(asked, NOT_OUT)
            self._quiet(asked)
            asked = None
        tried = _tried(runs(self.config, self.root), found.commit)
        if tried and not self.by_hand and not (tried.unsure and now - tried.ended >= AWAY_S):
            return None
        again = tried if tried and tried.unsure else None
        one = asked or ahead or again or _run(self.root, old.commit, found.commit, now)
        one.old, one.places, one.away, one.was = old.commit, old.places, old.away, old.places
        one.by = self.by if self.by_hand else one.by or self.by
        if one.state == ASKS:
            if not one.yes:
                return None
            self._quiet(one)
        else:
            if one is not ahead:
                one.at, one.ended, one.why, one.unsure = now, 0, "", False
                one.notes, one.asks, one.alone = [], {}, []
                self._keeps(one, FIRST)
                if wrong := self._wrong(one):
                    return self._stays(one, wrong, said=bool(again) and one.unsure)
            if self.how.yes != NOBODY and not (self.by_hand and self.how.yes == LEAD):
                self._asks(one)
                return None
        self._goes(one, told=bool(again))
        return one

    def _later(self, now: float) -> bool:
        one = next((x for x in reversed(runs(self.config, self.root)) if x.seen_at), None)
        if not one or one.state != LIVE or not self.how.look or one.later >= len(LATER_S) or now - one.seen_at < LATER_S[one.later]:
            return False
        one.later = sum(now - one.seen_at >= x for x in LATER_S)
        self._keeps(one)
        worse, _ = self._bad_twice(one, Look(dict.fromkeys(one.known, "")))
        if not worse or self._place_by_place(one, worse):
            self._keeps(one)
            return False
        self._goes_back(one, [*worse.values()])
        return True

    def _local_automatic(self) -> bool:
        return not self.by_hand and not self.job and _local_line(self.how)

    def _still(self, asked: Run, found: Ready) -> bool:
        if asked.new not in found.commits:
            return False
        if self._local_automatic() and (not found.commit or not _in(self.root, asked.new, found.commit)):
            return False
        after = between(self.root, asked.new, found.commit or asked.new)
        return not _mended(asked, after, {asked.new})

    def _stays(self, one: Run, wrong: Sequence[str], *, said: bool = False) -> Run:
        one.why = " ".join(wrong)
        if self._end(one, NOT_OUT) and not said:
            self._says(one, f"Not sent, and nothing has changed for anybody: {one.why}")
        return one

    def _wrong(self, one: Run) -> list[str]:
        try:
            if wrong := first(self.root, self.how, one.old, one.new, self._log(one)):
                return wrong
        except Unseen as exc:
            return self._unseen(one, f"Nobody could look at it: {exc.said}")
        with ThreadPoolExecutor(1) as beside:
            checks = beside.submit(self._checks, one)
            ways = self._ways(one)
            if not checks.done():
                self._does(one, "is checked")
            wrong, nobody = checks.result()
        if certain := [*([] if one.unsure else ways), *([] if nobody else wrong)]:
            one.unsure = False
            return certain
        return self._unseen(one, " ".join([*ways, *wrong])) if ways or wrong else []

    def _checks(self, one: Run) -> tuple[list[str], bool]:
        from harness_core import landing

        if not self.how.check or landing.Lands(self.config, self.root).green(one.old, one.new):
            return [], False

        def lies() -> bool:
            return names_commit(self.how.check) or _commit(self.root, "HEAD") == one.new

        said = call(self.how.check, self.root, self._env(one), self.how.limit_s, self._log(one), stop=self.stop) if lies() else None
        if not said or not lies():
            return ["Nobody could check it: `check` doesn't say $COMMIT, so it sees the main checkout, and another version lies there"], True
        if said.code in (None, AGAIN):
            return [f"Nobody could check it: {said.last}"], True
        return [f"The check says no: {said.last}"] if said.code else [], False

    def _ways(self, one: Run) -> list[str]:
        from harness_core import ways, ways_go

        if not workspace_policy.load_section(self.root, "ways"):
            return []
        try:
            result = ways.run(self.root, one.old, one.new, purpose="release", stop=self.stop, tell=partial(self._does, one))
        except HarnessError as exc:
            return self._not_gone(one, exc.code)
        if result.nobody:
            return self._not_gone(one, result.ways[0].said)
        for way in result.ways:
            if way.alone:
                one.alone.append(f"The way `{way.name}`: {threads.one_line(way.alone, 200)}")
            if way.state == ways_go.UNASKED:
                one.asks[way.name] = threads.one_line(way.said, 600)
            if way.state == ways_go.NOT_GONE:
                one.notes.append(f"The way `{way.name}`, {way.state}: {threads.one_line(way.said, 160)}")
        if result.why:
            one.notes.append(f"The main ways were not compared: {result.why}")
        return [f"`{way.name}` fails now and didn't before: {threads.one_line(way.said, 160)}" for way in result.ways if way.state == ways_go.FAILS]

    def _not_gone(self, one: Run, why: str) -> list[str]:
        why = f"{_NOT_GONE}: {threads.one_line(why, 160).rstrip('.')}"
        if self.unseen:
            one.notes.append(f"{why}. {one.by} has sent it all the same.")
            return []
        one.unsure = True
        return [f"{why}. Whoever has looked themselves sends it with `harness live go --unseen`"]

    def _unseen(self, one: Run, why: str) -> list[str]:
        one.unsure = True
        return [f"{threads.one_line(why, 360).rstrip('.')}. It is tried again every {AWAY_S // 60} minutes, and said only once."]

    def _asks(self, one: Run) -> None:
        self._keeps(one, ASKS)
        if self.how.yes == PERSON:
            one.decision = _on_ticket(self.root, one)
            self._keeps(one)
        what = f"{one.commits} change{'s' * (one.commits != 1)}, the last one: {one.title}"
        yes = f"`harness live yes {one.key}`"
        if self.how.yes == PERSON:
            text = f"Ready to go live in {self.root.name}: {what}. Ask the person once, in one sentence: what they will see, and that nothing changes without their yes. Then {yes} or `harness live no {one.key} WHY`."
        else:
            text = f"Ready to go live in {self.root.name}: {what}. Yes: {yes}. No: `harness live no {one.key} WHY`. Without an answer it stays as it is."
        who_hears.matter(self.config.state, self._part(one), "LIVE", desk.clean(text, "the question", desk.LETTERS), kind=desk.WORD, folder=self.root)

    def _env(self, one: Run, place: str = "") -> dict[str, str]:
        return {"COMMIT": one.new, "LIVE": one.old, "PLACE": place}

    def _restore(self, one: Run, place: str) -> str:
        if one.attempts.get(place) not in (None, "single"):
            return _installed(one, place) or one.old
        return one.old

    def _by_hand(self, one: Run, now: Seen) -> dict[str, str]:
        found = {name: at for name, at in now.places.items() if at not in (one.old, one.new, one.was.get(name), _installed(one, name))}
        if found.keys() <= one.was.keys():
            return found
        before = [*itertools.takewhile(lambda x: x.id != one.id, runs(self.config, self.root))]

        def older(name: str, at: str) -> bool:
            then = (at for x in reversed(before) for at in (x.places.get(name), x.was.get(name)) if at)
            last = next(filter(None, (_commit(self.root, x) for x in then)), at)
            return last != at and _in(self.root, at, last)

        return {name: at for name, at in found.items() if name in one.was or not _in(self.root, at, one.new) or older(name, at)}

    def _refused(self, one: Run) -> str:
        who_read.hears(self.config.state, now := time.time())
        since = between(self.root, one.old, one.new)
        said, facts = _said(self.config, self.root, one.old, since, now, one.new, self.how)
        if self._local_automatic() and (held := _held(facts, since)):
            return _HELD + next(iter(held.values()))
        no = [
            f"{x[:9]} {threads.one_line(its.title, 70)}"
            for x, its in said.items()
            if its.state == who_read.NO or its.state == who_read.LOOK and not (self.by_hand and its.words[0].at < one.at)
        ]
        return _REFUSED + no[-1] + (f", and {len(no) - 1} more" if len(no) > 1 else "") + "." if no else ""

    @contextmanager
    def _start(self, one: Run) -> Generator[None]:
        check_objections(self.config, self.root, one.old, one.new)
        yield

    def _goes(self, one: Run, *, told: bool = False) -> None:
        if not (now := self._now_live(one)):
            self._stays(one, self._unseen(one, "Nobody can see what is live"), said=told)
            return
        if hand := self._by_hand(one, now):
            self._stays(one, [f"{_where(hand)}. Somebody has sent that by hand, so it stays. `harness live go` sends this one all the same."])
            return
        before = _looks(self.root, self.how, one, self._log(one))
        try:
            no = self._refused(one)
        except readings.broken():
            if not self._local_automatic():
                raise
            no = _HELD + "the desk could not be checked."
        if no:
            self._stays(one, [no])
            return
        env = self._env(one)
        if (
            not self.by_hand
            and not self.unseen
            and not told
            and not one.decision
            and not one.yes
            and not before.unsure
            and (self.how.put, self.how.seen, self.how.look, self.how.yes) == (_RELEASE_PUT, "harness release seen", "harness release look", NOBODY)
        ):
            one.batch, one.policy = token_hex(16), _policy(self.root, self.how)
            env["HARNESS_LIVE_BATCH"] = one.batch
        self._keeps(one, GOES)
        began = self.clock()

        def late() -> None:
            self._says(one, f"It has been going out for {LATE_S // 60} minutes and doesn't run yet. {self._last(one)}")

        starting = self.job.start(one, env) if self.job else None
        if self._local_automatic():
            env["HARNESS_LIVE_AUTO"] = one.old
            starting = self._start(one)
        try:
            said = call(self.how.put, self.root, env, self.how.limit_s, self._log(one), late, leaves=True, starting=starting)
        except Unseen as exc:
            self._stays(one, [exc.said])
            return
        if self.job:
            self.job.code = said.code
        if said.code == AGAIN and self._local_automatic() and said.last.startswith(_HELD):
            self._stays(one, [said.last])
            return
        if one.batch and said.code == 0:
            _record_delivery(self.config, self.root, one)
        wait = max(30.0, min(LATE_S, LATE_S - (self.clock() - began))) if said.code == 0 else 0
        until = self.clock() + wait
        while not (there := self._there(one)) and self.clock() < until:
            self.sleep(5)
        if not there:
            now = self._now_live(one)
            if said.code == AGAIN and now and one.old in now.places.values():
                self._stays(one, self._unseen(one, said.last), said=told)
                return
            what = "nobody can see what is live" if not now else f"{now.commit[:9]} is live"
            one.why = f"It isn't running: {what}. `put` {self._how(said)}: {said.last}"
            if now and one.old in now.places.values() or not self.how.back:
                self._end(one, NOT_OUT)
                self._says(one, one.why)
            else:
                self._goes_back(one, [one.why])
            return
        one.seen_at = time.time()
        if said.code != 0:
            one.notes.append(f"`put` {self._how(said)}: {said.last}")
        one.known, one.missed = [*before.bad], [*one.away]
        self._keeps(one, WATCHED)
        self._watches(one, before)

    @staticmethod
    def _how(said: Said) -> str:
        return "was ended because it took too long" if said.code is None else f"ended with {said.code}"

    def _last(self, one: Run) -> str:
        text = self._log(one).read_text(errors="replace")[-4000:].splitlines()
        last = next((x for x in reversed(text) if x.strip()), "It has said nothing.")
        return f"The last it said: {threads.one_line(last, 160)}"

    def _there(self, one: Run) -> bool:
        if not (now := self._now_live(one)):
            return False
        _sees(one, now)
        return one.new in now.places.values()

    def _watches(self, one: Run, before: Look) -> None:
        began, unsure = self.clock(), ""
        for after in LOOKS if self.how.look else LOOKS[:1]:
            self.sleep(max(0.0, after - (self.clock() - began)))
            worse, unsure = self._bad_twice(one, before)
            if unsure:
                one.installations = {}
            if worse and not self._place_by_place(one, worse):
                self._goes_back(one, [*worse.values()])
                return
        _outstanding(one, one.places)
        self._end(one, LIVE)
        self._quiet(one)
        its = [x for x in one.notes if not x.startswith(_WENT)]
        self._still_open(one, [*one.steps, *its, *filter(None, (one.why, unsure, self._to_writers(one)))])

    def _bad_twice(self, one: Run, before: Look) -> tuple[dict[str, str], str]:
        worse, unsure = self._worse(one, before)
        if worse:
            self.sleep(SURE_S)
            again, unsure = self._worse(one, before)
            worse = {x: said for x, said in worse.items() if x in again}
        return worse, unsure

    def _worse(self, one: Run, before: Look) -> tuple[dict[str, str], str]:
        now = self._now_live(one)
        if not now:
            return {}, "Nobody could see whether it still runs."
        bad = dict[str, str]()
        if one.new not in now.places.values():
            bad["gone"] = f"It doesn't run any more: {now.commit[:9]} does."
        _sees(one, now)
        its = _looks(self.root, self.how, one, self._log(one))
        one.steps = its.steps
        hand = self._by_hand(one, now)
        bad |= {x: said for x, said in its.bad.items() if x not in before.bad and _of_place(said, now.places) not in hand}
        return bad, its.unsure

    def _place_by_place(self, one: Run, worse: Mapping[str, str]) -> bool:
        where = {_of_place(x, one.places) for x in worse.values()}
        if not where:
            return True
        rest = {name for name, at in one.places.items() if at == one.new} - where
        if "" in where or not rest or "PLACE" not in self.how.back or self._data(one, where):
            return False
        for place in sorted(where):
            its = [x for x in worse.values() if _of_place(x, one.places) == place]
            old = self._restore(one, place)
            said = call(self.how.back, self.root, self._env(one, place) | {"LIVE": old}, self.how.limit_s, self._log(one), leaves=True)
            now = self._now_live(one)
            if back := now and now.places.get(place) == old:
                one.places[place], one.had = old, [x for x in one.had if x != place]
            one.notes.append(f"{_WENT[0] if back else _WENT[1]} on {place}, the others keep it: {its[0]}" + ("" if back else f" ({said.last})"))
            self._says(one, one.notes[-1])
        return True

    def _data(self, one: Run, where: Collection[str]) -> list[str]:
        bases = {one.old, *(self._restore(one, place) for place in where)}
        if len(bases) == 1:
            out = calm_git.look(self.root, "diff", "--name-only", "--no-renames", one.old, one.new, "--")
        else:
            pairs = "".join(f"{one.new} {base}\n" for base in bases)
            out = calm_git.look(self.root, "diff-tree", "--stdin", "-r", "--no-commit-id", "--name-only", "--no-renames", data=pairs.encode())
        return [x for x in out.decode(errors="replace").splitlines() if _DATA.search(x)]

    def _goes_back(self, one: Run, why: Sequence[str]) -> None:
        one.why = " ".join(why)
        one.outstanding = []
        self._drops()
        now = self._now_live(one)
        its = [name for name, at in now.places.items() if at == one.new] if now else []
        if now and not its:
            back = one.old in now.places.values()
            one.missed = [*now.away]
            self._end(one, BACK if back else NOT_OUT)
            again = f" It goes out again with a commit that says `Mends: {one.key}`." if back else ""
            self._says(one, f"{_where(now.places)}, and the harness has taken nothing back: somebody was faster, and that stays. Seen: {one.why}{again}")
            return
        hand = self._by_hand(one, now) if now else {}
        bars = f"Nothing more goes out by itself until a commit says `Mends: {one.key}` or takes it back."
        if data := self._data(one, its):
            self._end(one, NO_WAY)
            self._says(one, f"WORSE, and it changes stored data ({data[0]}), so it doesn't go back by itself. Decide now. {bars} Seen: {one.why}")
            return
        if not self.how.back:
            self._end(one, NO_WAY)
            self._says(one, f"WORSE, and the project names no way back. {bars} Seen: {one.why}")
            return
        if hand and "PLACE" not in self.how.back:
            self._end(one, NO_WAY)
            self._says(one, f"WORSE, and `back` would also take what somebody has sent by hand: {_where(hand)}. Decide now. {bars} Seen: {one.why}")
            return
        began, said = self.clock(), Said(0, "", "")
        restore = one.batch and any(self._restore(one, name) != one.old for name in its)
        for place in its if hand else [""]:
            env = self._env(one, place)
            if restore:
                env["HARNESS_BACK_BATCH"] = one.batch
            last = call(self.how.back, self.root, env, self.how.limit_s, self._log(one), leaves=True)
            said = last if said.code == 0 else said
        while True:
            now = self._now_live(one)
            if (back := now and one.new not in now.places.values()) or self.clock() - began > LATE_S / 2:
                break
            self.sleep(5)
        if now:
            one.places, one.away, one.missed = now.places, now.away, [*now.away]
        took = f"{round(self.clock() - began)} s"
        self._end(one, BACK if back else NO_WAY)
        if back:
            self._says(
                one, f"Went back by itself in {took}, {one.old[:9]} runs again. Seen: {one.why} It goes out again with a commit that says `Mends: {one.key}`."
            )
        else:
            self._says(one, f"WORSE, AND IT COULD NOT GO BACK: `back` {self._how(said)}: {said.last} {bars} Seen: {one.why}")

    def _come_back(self, now: Seen) -> None:
        all_ = runs(self.config, self.root)
        latest = _current(all_)
        late = _late(self.config, latest) if latest and self.how.put == _RELEASE_PUT and (latest.missed or latest.outstanding) else set[str]()
        due = latest and time.time() >= max(latest.ended, latest.retry_at) + AWAY_S
        for one, place in _owed(self.how, all_):
            if place not in now.places:
                continue
            forward = one.state == LIVE
            command, want = (self.how.put, one.new) if forward else (self.how.back, self._restore(one, place))
            guarded = forward and command == _RELEASE_PUT
            proof = None
            if guarded and now.places[place] != want:
                if one is not latest or not due or place not in late or place in one.had or place in now.away or place in one.diverged:
                    continue
                if (expected := now.places[place]) != one.old:
                    if self.returning or self.by_hand or not (proof := catch_up(self.root, self.how, all_, place, expected)):
                        continue
                command = _RETRY_PUT
            others = {name: at for name, at in now.places.items() if name not in one.missed}
            hand = self._by_hand(one, now) if forward else {}
            if forward and others and want not in others.values():
                hand = others | hand
            if forward:
                hand |= {name: at for name, at in others.items() if name in one.had and at == one.old}
            if hand and now.places[place] != want:
                if guarded:
                    continue
                its = "that" if place in hand else f"another one to {', '.join(hand)}"
                said = f"{self.root.name}: {place} was away, answers again and has {now.places[place][:9]}, not {want[:9]}. Somebody has sent {its} by hand, so {place} stays as it is until the next version goes out."
                who_hears.matter(self.config.state, f"{self._part(one)}.{place}", "LIVE", threads.one_line(said, desk.LETTERS), folder=self.root)
            elif forward and now.places[place] != want or not forward and now.places[place] == one.new:
                before = _looks(self.root, self.how, one, self._log(one))
                if guarded:
                    if not _healthy(before, one, place):
                        continue
                    fresh = self._now_live(one)
                    if fresh and fresh != now:
                        _observe(self.config, self.root, self.how, one, fresh, locked=True)
                        return
                    if not fresh or want not in fresh.places.values() or not may_retry(self.config, self.root, now.places[place], want, place, proof=proof):
                        continue
                    one.retry_at = time.time()
                    one.attempts[place] = token_hex(16) if proof else "single"
                    if not self._keeps(one):
                        return
                    if proof:
                        self.returning = one, place, before
                        continue
                env = self._env(one, place)
                if not forward:
                    env["LIVE"] = want
                said = call(command, self.root, env, self.how.limit_s, self._log(one), leaves=True)
                there = self._now_live(one)
                if not there or place not in there.places or place in there.away:
                    continue
                now = there
                if now.places[place] != want:
                    self._says(one, f"{place} still has {now.places[place][:9]}: {said.last}")
                elif forward:
                    _sees(one, there)
                    worse, _ = self._bad_twice(one, before)
                    self._place_by_place(one, {x: said for x, said in worse.items() if _of_place(said, one.places) == place})
                    now = Seen(one.places, one.away)
            one.missed = [x for x in one.missed if x != place]
            if forward and now.places.get(place) != want:
                _sees(one, now)
            self._keeps(one)

    def _catch_up(self, one: Run, place: str, before: Look) -> None:
        self.returning = None
        env = self._env(one, place) | {"LIVE": _installed(one, place), "AFTER": one.attempts[place]}
        said = call(_CATCH_UP, self.root, env, self.how.limit_s, self._log(one))
        with files.exclusive_lock(self.folder / "one.lock", timeout_s=0):
            all_ = runs(self.config, self.root)
            if (
                not all_
                or (current := all_[-1]).state != LIVE
                or current.batch != one.batch
                or current.attempts != one.attempts
                or current.new != one.new
                or plan(self.root) != self.how
                or _line(self.root, self.how) != one.new
            ):
                return
            there = self._now_live(current)
            if not there or place not in there.places or place in there.away:
                return
            _observe(self.config, self.root, self.how, current, there, locked=True)
            if there.places[place] != current.new:
                self._says(current, f"{place} still has {there.places[place][:9]}: {said.last}")
                return
            worse, _ = self._bad_twice(current, before)
            self._place_by_place(current, {x: reason for x, reason in worse.items() if _of_place(reason, current.places) == place})
            self._keeps(current)

    def _part(self, one: Run) -> str:
        return f"live.{self.folder.name}.{one.id}"

    def _quiet(self, one: Run) -> None:
        state = self.config.state
        who_hears.matter(state, self._part(one), "", "")
        if one.told:
            with suppress(*neighbours.broken()), desk.writing(state) as db:
                for thread in one.told:
                    desk.reports(db, f"{self._part(one)}.{thread}", None, {})
            one.told = []
            self._keeps(one)

    def _says(self, one: Run, text: str) -> None:
        head = f"{one.key}, {self.root.name} {one.new[:9]}: "
        said = threads.one_line(head + text, desk.LETTERS)
        state = self.config.state
        if not who_hears.matter(state, self._part(one), "LIVE", said, folder=self.root):
            print(f"Nobody could be told: {said}", file=sys.stderr)
        with suppress(*neighbours.broken(), TimeoutError):
            if not (here := threads.machine()):
                return
            who, at = self._writers(one, desk.world(state, here)), time.time()
            with desk.writing(state) as db:
                for to in who:
                    desk.reports(db, f"{self._part(one)}.{to[1]}", to, {"LIVE": (said, at)})
            one.told = sorted(thread for _, thread in who)
            self._keeps(one)
            desk.spread(state, at)

    def _writers(self, one: Run, world: desk.World) -> set[Address]:
        its = between(self.root, one.old, one.new)
        known = readings.known(self.config.state, world, time.time())
        handed = [(x.tip, x.sender) for x in world.lines if x.ready and x.tip]
        handed += [(x.tip, x.writer) for x in known.readings]
        full = who_has.commits_of(self.root, [tip for tip, _ in handed])
        who = {by for commit, (_, by) in zip(full, handed, strict=True) if commit in its}
        own = [id_ for id_, commit in its.items() if len(commit.parents) < 2]
        made = who_made.threads_of(self.root, own[-50:], 5).values()
        who |= {(world.here, thread) for thread in made if thread}
        return {threads.follow(world.moves, by) for by in who}

    def _to_writers(self, one: Run) -> str:
        if not one.asks:
            return ""
        state, now, here = self.config.state, time.time(), threads.machine()
        rows = [f"The way `{name}`: {said}" for name, said in one.asks.items()]
        with suppress(*neighbours.broken(), TimeoutError):
            world = desk.world(state, here)
            who = sorted(x for x in self._writers(one, world) if who_hears.reach(world, x).how in (who_hears.STEP, who_hears.WAKE))
            text = "\n".join(
                [
                    f"{one.key}, {self.root.name} {one.new[:9]}, is live, and something of yours is in it. On the main ways something else comes out now, and no commit and no ticket asks for it:",
                    *(f"- {row}" for row in rows),
                    f"Did you mean that? Then there is nothing to do: the next version is compared with this one. If not, repair it today. If it isn't from you, {f'leave it: {len(who) - 1} more who wrote something of this version read the same' if len(who) > 1 else 'tell your lead'}.",
                    f"To see all of it: `harness ways run {' '.join(one.asks)} --old {one.old[:12]} --new {one.new[:12]}`.",
                ]
            )
            if [x for x in who if older_told.sends(state, world, x, f"live {one.id}", text, now)]:
                return ""
        return f"Nobody who wrote it can be reached, and nobody has asked for this: {' '.join(rows)}"

    def _still_open(self, one: Run, said: Sequence[str]) -> None:
        state, now = self.config.state, time.time()
        with suppress(*neighbours.broken()):
            if not (here := threads.machine()):
                return
            lead = who_hears.belongs(desk.world(state, here), desk.works_in(self.root))
            text = threads.one_line(f"{self.root.name} {one.new[:9]} is live. Still to do or to know: {'. '.join(x.rstrip('.') for x in said)}.", desk.LETTERS)
            with desk.writing(state) as db:
                desk.reports(db, f"live.{self.folder.name}", lead, {"LIVE": (text, now)} if said else {})
            desk.spread(state, now)


def mine(config: paths.HarnessPaths, how: Plan) -> bool:
    from harness_core import shared

    if how.on:
        return how.on == neighbours.name_here(config.state)
    place = shared.place(config)
    return place is None or place.here


def look(state: Path, world: desk.World, now: float) -> None:
    from harness_core import landing, live_pair, live_setup, older

    config, roots = paths.resolve(), older.repositories(state)
    live_setup.look(config, world, roots, now)
    ids = {root: repo for repo, root in roots.items()}
    for root in ids:
        with suppress(HarnessError, OSError):
            if (how := _goes_live(root)) and live_setup.permitted(config, root, how, world):
                since = live_pair.since(root, how, ids, world, now) if how.staging is True or how.via else now
                landing.begins(config, root, since)
                ours = mine(config, how)
                if how.put and (world.now((desk.PART, ids[root]))[0] == world.here if coordinated(root, repo=ids[root]) else ours):
                    due(config, root, how, world, now)
                if ours:
                    landing.due(config, root, now)


def hears(state: Path, now: float) -> None:
    from harness_core import landing, live_setup, neighbours_list, older, readings

    broken = (*neighbours.broken(), LookupError, TypeError)
    config, roots = paths.resolve(), set[Path]()
    with suppress(*broken):
        with neighbours.opened(state) as db:
            said = neighbours_list.parts(db, neighbours_list.THREADS) if db else []
        rows = (x for one in said for x in one.said.get("readings", {}).get("readings", ()))
        yes = {x["id"] for x in rows if x["state"] == readings.GO}
        heard = files.ensure_private_dir(config.ensure_state_dir(config.state) / "live", base=config.state) / "heard.json"
        if yes - {*cast(Row, files.read_state(heard, default={"yes": []}))["yes"]}:
            files.atomic_write(heard, json.dumps({"yes": sorted(yes)}).encode())
            roots = {*older.repositories(state).values()}
    for root in roots:
        with suppress(*broken):
            if (how := _goes_live(root)) and mine(config, how) and live_setup.permitted(config, root, how):
                landing.due(config, root, now)


def goes_by_itself(how: Plan) -> bool:
    return bool(how.put and how.seen or how.via) or how.line.startswith(REMOTE)


def _goes_live(root: Path) -> Plan | None:
    file = root / ".harness.toml"
    if not file.is_file() or b"[live]" not in file.read_bytes():
        return None
    how = plan(root)
    return how if goes_by_itself(how) else None


def due(config: paths.HarnessPaths, root: Path, how: Plan, world: desk.World, now: float) -> None:
    if how.staging:
        from harness_core import staging

        staging.due(config, root, how, now)
        return
    last = store(config, root).with_name(_LOOKED)
    before = cast(Row, files.read_state(last, default={}))
    for one in runs(config, root):
        if one.state == ASKS and not one.yes:
            _hears(config, root, world, one)
    all_ = runs(config, root)
    open_ = [one for one in all_ if one.state in OPEN]
    signs = {
        "tip": _line(root, how),
        "words": max((w.at for w in who_read.known(config.state, now)[0]), default=0),
        "yes": [one.id for one in open_ if one.yes],
    }
    stuck = [one for one in open_ if one.state != ASKS and now - one.at > LATE_S]
    later = any(one.state == LIVE and one.later < len(LATER_S) and now - one.seen_at >= LATER_S[one.later] for one in [x for x in all_ if x.seen_at][-1:])
    unsure = any(one.state == NOT_OUT and one.unsure for one in all_[-1:])
    asks_s = AWAY_S if unsure or _owed(how, all_) else 3600
    if before.get("signs") == signs and not stuck and not later and now - before.get("at", 0) < asks_s:
        return
    if busy(last.with_name("one.lock")):
        if not busy(last.with_name(_NEXT_LOCK)) and coming(config, root, how, now):
            begin(root, ahead=True)
        return
    files.atomic_write(last, json.dumps({"signs": signs, "at": now}).encode())
    begin(root)


def busy(lock: Path) -> bool:
    try:
        with files.exclusive_lock(lock, timeout_s=0):
            return False
    except HarnessError as exc:
        if exc.code not in ("state_lock_busy", "state_lock_reentrant"):
            raise
        return True


def begin(root: Path, *, ahead: bool = False, lands: bool = False, visit: str = "") -> None:
    call_ = [sys.executable, "-m", "harness_cli", "live", "--workspace", str(root), "go", "--by-itself", *["--ahead"] * ahead, *["--lands"] * lands]
    if visit:
        call_.extend(["--visit", visit])
    if manager := shutil.which("systemd-run"):
        names = [
            f"--setenv={k}={v}"
            for k in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "T3CODE_HOME")
            if (v := os.environ.get(k))
        ]
        env = {"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}", **os.environ}
        unit = [
            f"--unit=harness-live-{own_changes.identity(root)[:12]}{'-next' * ahead}{'-lands' * lands}",
            f"--working-directory={root}",
            f"--property=RuntimeMaxSec={processes.APART_S}",
        ]
        with suppress(OSError, subprocess.SubprocessError):
            if not subprocess.run(
                [manager, "--user", "--quiet", "--collect", *unit, *names, "--", *call_], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=20
            ).returncode:
                return
    processes.apart(call_)


def cut(root: Path, base: str, tip: str, found: Collection[str]) -> str:
    all_ = {id_: {*one.files} for id_, one in between(root, base, tip).items() if one.files}
    files_ = {file for its in all_.values() for file in its}
    bad = set[str]()
    for one in found:
        named = {file for file in files_ for at in _NAMED.findall(one) if file == at or file.endswith(f"/{at}")}
        if not named:
            return ""
        bad |= named
    stays = set[str]()
    while more := {id_ for id_, its in all_.items() if id_ not in stays and its & bad}:
        stays |= more
        bad |= {file for id_ in more for file in all_[id_]}
    goes = [id_ for id_ in all_ if id_ not in stays]
    if not goes or not any(Path(file).suffix not in _LOOKS_ONLY for id_ in goes for file in all_[id_]):
        return ""
    names = ", ".join(id_[:9] for id_ in goes[:4]) + (f" and {len(goes) - 4} more" if len(goes) > 4 else "")
    return f"The second no. {len(goes)} of {len(all_)} commits could go out now: {names}. No finding is about them, and they share no file with the others. Say yes and the writer hands in just these, with nothing added, and the rest becomes a piece of its own."


def _on_ticket(root: Path, one: Run) -> str:
    from harness_core import colophon_tickets

    its = between(root, one.old, one.new)
    keys = [key for x in its.values() for key in colophon_tickets.ISSUE_KEY_RE.findall(x.text) if not key.startswith("LIVE-")]
    if not keys:
        return ""
    titles = [threads.one_line(x.title, 90) for x in its.values() if x.files][-3:]
    text = f"May this go live in {root.name}? {'; '.join(titles)}. Until you say yes, everything stays as it is."
    with suppress(HarnessError):
        said = colophon_tickets.call(
            ["decision", "request", keys[-1], "--question", text, "--choice", _SAY_YES, "--choice", _SAY_NO, "--idempotency-key", one.key, "--json"]
        )
        return str(cast(Row, said).get("id", ""))
    return ""


def _answered(world: desk.World, part: str, one: Run) -> tuple[str, str]:
    if one.decision:
        from harness_core import colophon_tickets

        with suppress(HarnessError):
            said = cast(Row, colophon_tickets.call(["decision", "view", one.decision, "--json"], timeout=8))
            if said.get("state") == "answered":
                return str(said.get("answer") or ""), "the person, on the ticket"
    here = threads.machine()
    for ask in world.asks:
        if ask.sender == (here, part) and ask.kind == desk.WORD and (text := world.mark(ask.id).said):
            return text, "the lead, on the desk"
    return "", ""


def _hears(config: paths.HarnessPaths, root: Path, world: desk.World, one: Run) -> None:
    part = f"live.{store(config, root).parent.name}.{one.id}"
    text, who = _answered(world, part, one)
    if _YES.match(text):
        answer(config, root, one.key, who)
    elif _NO.match(text):
        answer(config, root, one.key, who, threads.one_line(text, 200))


def answer(config: paths.HarnessPaths, root: Path, key: str, who: str, no: str = "") -> Run:
    found = [one for one in runs(config, root) if one.state == ASKS and key in ("", one.key, one.id)]
    if not found:
        raise HarnessError("live_nothing_asked")
    one = found[-1]
    if no:
        one.why, one.state, one.ended = f"{who} said no: {no}", NOT_OUT, time.time()
    else:
        one.yes = who
    _keep(config, root, one)
    who_hears.matter(config.state, f"live.{store(config, root).parent.name}.{one.id}", "", "")
    return one


def shown(config: paths.HarnessPaths, root: Path, now: float, *, tickets: bool = False) -> tuple[Row, list[str]]:
    from harness_core import landing

    how = plan(root)
    recorded = runs(config, root)
    before = _status_runs(recorded)
    repo = own_changes.identity(root)
    log = _store(config, repo).with_name(f"asked-{token_hex(3)}.log")
    try:
        its = places(root, how, log)
        trouble = ""
    except Unseen as exc:
        its, trouble = Seen({}, {}), exc.said
    finally:
        log.unlink(missing_ok=True)
    all_ = runs(config, root)
    changed = tickets and recorded != all_
    current, going = _status_runs(all_)
    old = its.commit
    since = next((one for one in reversed(all_) if one.new == old and one.seen_at), None)
    title = since.title if since else ""
    if not title and _commit(root, old):
        title = calm_git.look(root, "log", "-1", "--no-merges", "--format=%s", old, missing=True).decode(errors="replace").strip()
    found = ready(config, root, how, old, now)
    outstanding = dict[str, str]()
    waits = list[str]()
    if current:
        incoming = going.new if going and going.state in (GOES, WATCHED) and going.new != current.new else ""
        covered = {name for name, at in its.places.items() if at == incoming} if incoming else set[str]()
        if before == (current, going):
            _observe(config, root, how, current, its, going=going, covered=covered)
        outstanding = {name: current.new for name in current.outstanding if name not in covered}
        if outstanding:
            waits.append(_interrupted_wait(config, how, current, outstanding) or f"Still waiting for {current.new[:9]} on {', '.join(outstanding)}.")
    landed = landing.Lands(config, root).kept
    found = found._replace(waits=(*waits, *landed.get("waits", ()), *found.waits))
    follows = next((one for one in reversed(all_) if one.state in NEXT and one.old == (going.new if going else old)), None)
    way = [one for one in (going, follows) if one]
    back = next((one for one in reversed(all_) if one.state in (BACK, NO_WAY, NOT_OUT)), None)
    goes = between(root, old, way[-1].new) if way and old else {}
    more = [one for one in found.commits if one not in goes]
    where = [f"{name} has {at[:9]}" for name, at in its.places.items() if at != old]
    where += [f"{name} is away" for name in its.away]
    live = f"{old[:9]} {threads.one_line(title, 70)}" if old else f"nobody can see it: {trouble}"
    lines = [
        f"Live:       {live}" + (f", since {who_read.clock(since.seen_at)}" if since else "") + (f" ({', '.join(where)})" if where else ""),
        f"Ready:      {found.commit[:9]}, {len(more)} on the main line"
        + (" after what is on its way" if way else "")
        + (
            f". It didn't get out, so it goes again {f'every {AWAY_S // 60} minutes' if tried.unsure else 'with the next commit'}, or by `harness live go`"
            if (tried := _tried(all_, found.commit))
            else ""
        )
        if found.commit and more
        else f"Ready:      nothing{' more' if way else ''}. {found.behind} on the main line and not live",
        "On its way: "
        + (
            ". Then ".join(f"{one.key} {one.new[:9]} {one.title}, {one.does or one.state} since {who_read.clock(one.since or one.at)}" for one in way)
            or "nothing"
        ),
        f"Not live:   {back.key} {back.new[:9]}, {back.state} {who_read.clock(back.ended)}: {threads.one_line(back.why, 160)}"
        if back
        else "Not live:   nothing went back",
        f"Waits:      {'; '.join(found.waits[:2])}{f' And {len(found.waits) - 2} more.' if len(found.waits) > 2 else ''}"
        if found.waits
        else "Waits:      nothing",
    ]
    if tickets:
        from harness_core import live_tickets

        lines.extend(live_tickets.report(config.state, root, repo, recorded, its, landed, changed))
    return {
        "live": old,
        "places": its.places,
        "away": its.away,
        "outstanding": outstanding,
        "ready": found._asdict(),
        "runs": [asdict(one) for one in all_[-20:]],
    }, lines
