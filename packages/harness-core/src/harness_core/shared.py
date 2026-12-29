import calendar
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from secrets import token_hex
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    damaged_names,
    files,
    host,
    machines,
    neighbours,
    own_changes,
    parity,
    paths,
    radar,
    screen,
    threads,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID
from harness_core.processes import finish_group
from harness_core.trip import Machine

type Row = dict[str, Any]

AREA: Final = "refs/shared"
HEADS: Final = "heads"
OPEN: Final = "open"
BEFORE: Final = "before"
GOES: Final = {"refs/heads/": HEADS, "refs/harness/open/": OPEN}
_FINE: Final = re.compile(r"[^\x00-\x20\x7f~^:?*\[\\\\]+")
_NOT: Final = re.compile(r"\.\.|@\{|//|/\.|\.lock(/|$)|[./]$|^/")
_OVER: Final = re.compile(r"(\d{8}T\d{6}Z)-([0-9a-f]{12})")
_STAMP: Final = "%Y%m%dT%H%M%SZ"

ANSWER_S: Final = 20.0
LARGEST: Final = 16 << 20
_MARK: Final = b"harness-commits "
_MINE: Final = "secret.json"
_THEIRS: Final = "secrets.json"
_HEX: Final = re.compile(r"[0-9a-f]{64}")
JUST_S: Final = 20.0
NO_NAME: Final = "this machine doesn't know yet what the others call it. It does once another one has met it, see `harness radar`"


class No(ValueError):
    pass


class Later(No):
    pass


class Away(Later):
    pass


class Again(Later):
    pass


class Meant(No):
    pass


class Chosen(Meant):
    pass


_KINDS: Final = {"later": Later, "away": Away, "again": Again, "meant": Meant, "chosen": Chosen}  # fmt: skip


def refusal(no: No) -> Row:
    return {"no": str(no), "kind": type(no).__name__.lower()}


def refused(name: str, said: Row) -> No | None:
    if "no" not in said:
        return None
    return _KINDS.get(str(said.get("kind")), No)(f"{name} says: {plain(said['no'])}")


class Name(NamedTuple):
    machine: str
    kind: str
    rest: str
    over: str = ""

    def __str__(self) -> str:
        if self.over:
            return "/".join((AREA, self.machine, BEFORE, *self[1:]))
        return "/".join((AREA, *self[:3]))

    def was(self, commit: str, now: float) -> Name:
        stamp = time.strftime(_STAMP, time.gmtime(now))
        return self._replace(over=f"{stamp}-{commit[:12]}")

    @property
    def since(self) -> float:
        if not self.over:
            return 0.0
        with suppress(ValueError):
            then = time.strptime(self.over.partition("-")[0], _STAMP)
            return float(calendar.timegm(then))
        return 0.0


def named(ref: str) -> Name | None:
    parts = ref.split("/")
    if parts[:2] != AREA.split("/") or len(parts) < 5:
        return None
    if not _FINE.fullmatch(ref) or _NOT.search(ref) or not ref.isprintable():
        return None
    machine, kind, *rest = parts[2:]
    over = ""
    if kind == BEFORE:
        if len(rest) < 3 or not _OVER.fullmatch(rest[-1]):
            return None
        kind, *rest, over = rest
    if kind not in GOES.values() or not rest or not machines.NAME.fullmatch(machine):
        return None
    return Name(machine, kind, "/".join(rest), over)


class Listed(NamedTuple):
    good: dict[str, str]
    damaged: set[str]
    doubt: str


def listed(repo: Path, *below: str, decides: bool = False) -> Listed:
    warned: list[str] = []
    form = "--format=%(objectname) %(refname)"
    raw = parity.read(repo, "for-each-ref", form, *below, warned=warned)
    rows = (row.partition(" ") for row in os.fsdecode(raw).split("\n") if row)
    found = damaged_names.standing({ref: oid for oid, _, ref in rows}, warned)
    ways = damaged_names.ways(repo, warned, found, decides=decides, asked=below)
    rest = ways.pop(damaged_names.REST, None)
    here = {*own_changes.here(repo, {*found.values()})}
    good = {ref: oid for ref, oid in found.items() if oid in here}
    left = {ref for ref in ways if ref.startswith(below)}
    return Listed(good, left | (found.keys() - good.keys()), rest.said if rest else "")


def local(ref: str) -> tuple[str, str] | None:
    for begins, kind in GOES.items():
        if ref.startswith(begins):
            return kind, ref.removeprefix(begins)
    return None


def goes(ref: str) -> bool:
    kind = local(ref)
    return bool(kind and named(str(Name("x", *kind))))


TWO_WAYS: Final = "commits_two_ways"


class Place(NamedTuple):
    name: str
    there: Machine
    here: bool


def place(config: paths.HarnessPaths) -> Place | None:
    if "machines" not in host.settings(config):
        return None
    known = machines.load(config)
    return _at(config, known, name) if (name := machines.keeper(known)) else None


def ways(config: paths.HarnessPaths) -> list[str]:
    if "machines" not in host.settings(config):
        return []
    known = machines.load(config)
    keeper = machines.keeper(known)
    if keeper and keeper != neighbours.name_here(config.state):
        return [keeper]
    return [name for name, row in known.items() if row.get(machines.COPY)]


def goal(config: paths.HarnessPaths) -> Place | None:
    names, me = ways(config), neighbours.name_here(config.state)
    if not names or not me:
        return None
    if names[1:] or names == [me]:
        raise HarnessError(TWO_WAYS, detail={"one": names[0], "other": names[-1]})
    return _at(config, machines.load(config), names[0])


def _at(
    config: paths.HarnessPaths, known: Mapping[str, Mapping[str, Any]], name: str
) -> Place:
    return Place(
        name, machines.reach(known[name]), name == neighbours.name_here(config.state)
    )


def begin(
    there: Machine, word: str, errors: int = subprocess.DEVNULL, of: str = "commits"
) -> subprocess.Popen[bytes]:
    call = f'exec "$HOME/.local/bin/harness" {of} {word}; exit 127'
    line = subprocess.Popen(
        [*there.reach, there.shell or call],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=errors,
        bufsize=0,
        start_new_session=True,
    )
    if there.shell:
        assert line.stdin
        with suppress(BrokenPipeError):
            line.stdin.write(f"{call}\n".encode())
    return line


def say(fd: int, said: Row) -> None:
    raw = _MARK + json.dumps(said).encode() + b"\n"
    while raw:
        raw = raw[os.write(fd, raw) :]


def hear(fd: int) -> Row:
    line = bytearray()
    size = 0
    while one := os.read(fd, 1):
        size += 1
        if size > LARGEST:
            raise No("its answer is too long")
        if one != b"\n":
            line += one
            continue
        _, mark, text = line.partition(_MARK)
        if mark:
            with suppress(ValueError):
                said: object = json.loads(text)
                if isinstance(said, dict):
                    return cast(Row, said)
            raise No("its answer can't be read")
        line.clear()
    raise No("no answer")


def exactly(fd: int, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        if not (some := os.read(fd, min(size - len(data), 1 << 20))):
            raise No("the line broke off")
        data += some
    return bytes(data)


def plain(said: object) -> str:
    return screen.line(said)


_ENDS: Final = {
    2: "its harness is too old for this",
    126: "its harness can't be started",
    127: "no harness there",
    255: "no connection",
}


def ended(code: int | None) -> str:
    return _ENDS.get(code or 0, f"its harness ended with {code}")


def broke(line: subprocess.Popen[bytes], exc: Exception) -> str:
    with suppress(subprocess.TimeoutExpired):
        if (code := line.wait(2)) > 0:
            return ended(code)
    return str(exc) if isinstance(exc, No) else "the line broke off"


def file(config: paths.HarnessPaths, name: str) -> Path:
    return config.state / "shared" / name


def kept(config: paths.HarnessPaths, name: str) -> Row:
    with suppress(OSError, ValueError, HarnessError):
        said: object = files.read_state(file(config, name), default={})
        if isinstance(said, dict):
            return cast(Row, said)
    return {}


def keep(config: paths.HarnessPaths, name: str, said: Row) -> None:
    files.ensure_private_dir(file(config, name).parent, base=config.state)
    files.atomic_write(file(config, name), json.dumps(said).encode())


def change(
    config: paths.HarnessPaths, name: str, fn: Callable[[Row], files.JSON]
) -> None:
    files.ensure_private_dir(file(config, name).parent, base=config.state)
    files.update_state(
        file(config, name), lambda said: fn(said if isinstance(said, dict) else {})
    )


@lru_cache(1)
def _boot() -> str:
    with suppress(OSError):
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    with suppress(OSError, subprocess.SubprocessError):
        asked = ("/usr/sbin/sysctl", "-n", "kern.bootsessionuuid")
        return subprocess.run(
            asked, capture_output=True, text=True, timeout=ANSWER_S
        ).stdout.strip()
    return ""


def me(config: paths.HarnessPaths) -> Row:
    if not (name := neighbours.name_here(config.state)):
        raise Away(NO_NAME)
    held = kept(config, _MINE)
    good = bool(_boot()) and held.get("boot") == _boot()
    return {"name": name, "secret": held.get("secret", "") if good else ""}


def hold(config: paths.HarnessPaths) -> int:
    secret = hear(0).get("secret")
    good = isinstance(secret, str) and bool(_HEX.fullmatch(secret) and _boot())
    if good:
        keep(config, _MINE, {"boot": _boot(), "secret": secret})
    say(1, {"held": good})
    return 0


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def caller(config: paths.HarnessPaths, asked: Row) -> str:
    said = asked.get("who")
    row = cast(Row, said) if isinstance(said, dict) else {}
    name, secret = row.get("name"), row.get("secret")
    known = machines.load(config)
    if not isinstance(name, str) or name not in known:
        raise No(f"no machine in [machines] there is called {plain(name)!r}")
    last = kept(config, _THEIRS).get(name, {}).get("hash", "")
    if isinstance(secret, str) and hmac.compare_digest(_hash(secret), str(last)):
        return name
    lock = file(config, f"secret-{name}.lock")
    files.ensure_private_dir(lock.parent, base=config.state)
    with files.exclusive_lock(lock, timeout_s=2 * ANSWER_S):
        left = kept(config, _THEIRS).get(name, {}).get("at", 0)
        if not 0 <= time.time() - left < JUST_S:
            _leave(config, name, machines.reach(known[name]))
    raise Again(f"it has just left a new secret on {name}")


def _leave(config: paths.HarnessPaths, name: str, there: Machine) -> None:
    secret = token_hex(32)
    line = begin(there, "secret")
    assert line.stdin and line.stdout
    late = threading.Timer(ANSWER_S, finish_group, (line,))
    late.start()
    try:
        say(line.stdin.fileno(), {"secret": secret})
        if hear(line.stdout.fileno()).get("held") is not True:
            raise No("it did not keep the secret")
    except (No, OSError) as exc:
        why = broke(line, exc)
        raise Away(
            f"it can't sign in to {name} to see who that is ({why}), and tries again"
        ) from None
    finally:
        late.cancel()
        finish_group(line)
        line.stdin.close()
        line.stdout.close()
    new: files.JSON = {"hash": _hash(secret), "at": time.time()}
    change(config, _THEIRS, lambda known: {**known, name: new})


def _short(url: str) -> str:
    if "://" in url:
        url = url.partition("://")[2]
    elif ":" in url.partition("/")[0]:
        url = url.replace(":", "/", 1)
    host, _, path = url.partition("/")
    host = host.rpartition("@")[2].partition(":")[0].lower()
    return f"{host}/{path.strip('/').removesuffix('.git')}"


def addresses(repo: Path) -> list[tuple[str, str]]:
    raw = parity.read(
        repo, "config", "--get-regexp", r"^remote\..*\.url$", missing=True
    )
    return [
        (key.removeprefix("remote.").removesuffix(".url"), url)
        for key, _, url in (row.partition(" ") for row in os.fsdecode(raw).splitlines())
    ]


def about(repo: Path, urls: list[tuple[str, str]] | None = None) -> Row:
    name, first = (radar.repo_owner(repo) or repo).name, own_changes.identity(repo)
    if not first:
        raise Meant(f"{name} has no commit yet")
    if parity.history_cut(repo):
        raise Meant(f"{name} has only a part of its history (a shallow clone)")
    remotes = sorted(
        {_short(url) for _, url in (addresses(repo) if urls is None else urls)}
    )
    return {"first": first, "name": name, "remotes": remotes}


def others(config: paths.HarnessPaths, main: Path) -> list[str]:
    return [x for x in machines.load(config) if machines.may_have(config, x, main)]


def note_others(config: paths.HarnessPaths, main: Path, who: str, said: object) -> None:
    given = cast(list[object], said) if isinstance(said, list) else []
    names: list[files.JSON] = [one for one in given if isinstance(one, str)]
    key = f"{main}\n{who}"
    if kept(config, "others.json").get(key) != names:
        change(config, "others.json", lambda known: {**known, key: names})


def may_go(config: paths.HarnessPaths, main: Path, name: Name, to: str) -> bool:
    if name.machine == to:
        return True
    if name.machine == neighbours.name_here(config.state):
        return machines.may_have(config, to, main)
    return to in kept(config, "others.json").get(f"{main}\n{name.machine}", ())


def published(main: Path) -> list[str]:
    return own_changes.published(main, own_changes.lines_of(main), ())[1]


def line_names(repo: Path) -> set[str]:
    names = set(own_changes.lines_of(repo))
    with suppress(HarnessError, OSError):
        other = parity.line_override(parity.policy(repo), repo.name)
        if other:
            names.add(parity.REMOTE + other.removeprefix(parity.REMOTE))
    return {
        ref for ref in names if not ref.endswith("/HEAD") and goes("refs/heads/" + ref)
    }


def tracking(repo: Path, *patterns: str) -> dict[str, str]:
    how = "--format=%(refname) %(objectname) %(symref)"
    rows = parity.read(repo, "for-each-ref", how, *patterns)
    return {
        name: "" if sym else oid
        for name, oid, sym in (
            os.fsdecode(row).split(" ", 2) for row in rows.splitlines()
        )
    }


def copied_lines(
    repo: Path,
    tips: Mapping[str, str],
    match: Mapping[str, str] | None = None,
    *,
    urls: list[tuple[str, str]] | None = None,
) -> dict[str, str]:
    if not tips:
        return {}
    store = parity.store(repo)
    first = dict(reversed(addresses(repo) if urls is None else urls))
    found: dict[str, str] = {}
    for ref, tip in tips.items():
        remote = ref.removeprefix(parity.REMOTE).partition("/")[0]
        url = first.get(remote)
        if not url or match is not None and not match.get(ref):
            continue
        prefix = os.fsencode(f"{url}\0{ref}\0")
        with suppress(FileNotFoundError, NotADirectoryError):
            fd = os.open(
                store / "logs" / ref, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            )
            with os.fdopen(fd, "rb") as log:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise No("the log of a published name is not a file")
                entries = deque(log, maxlen=1) if match is None else log
                for entry in entries:
                    fields = entry.split(b" ", 2)
                    if (
                        len(fields) != 3
                        or fields[1] != tip.encode()
                        or not entry.endswith(b"\n")
                    ):
                        continue
                    mark = hashlib.sha256(prefix + entry).hexdigest()
                    if match is None or mark == match[ref]:
                        found[ref] = mark
                        break
    return found


def distances(repo: Path, other: Mapping[str, str]) -> dict[str, tuple[str, int, int]]:
    if not other:
        return {}
    columns = " ".join(f"%(ahead-behind:{oid})" for oid in other.values())
    form = f"--format=%(refname) %(objectname) {columns}"
    raw = parity.read(repo, "for-each-ref", form, *other)
    rows = {
        name: (oid, counts)
        for name, oid, *counts in (r.split() for r in os.fsdecode(raw).splitlines())
    }
    return {
        name: (rows[name][0], int(rows[name][1][2 * i]), int(rows[name][1][2 * i + 1]))
        for i, name in enumerate(other)
    }


def repositories(config: paths.HarnessPaths) -> dict[Path, Path]:
    found: dict[Path, Path] = {}
    for ws in {radar.canonical_workspace(Path(at)) for _, at in threads.for_work()[0]}:
        if not ws.is_dir() or not _on(config, ws):
            continue
        repos = list[Path]()
        with suppress(HarnessError):
            repos = parity.members(ws)
        for repo in repos:
            with suppress(HarnessError, OSError):
                main = radar.repo_owner(repo) or repo
                found.setdefault(parity.store(main).resolve(), main)
    return found


def _on(config: paths.HarnessPaths, ws: Path) -> bool:
    with (
        suppress(HarnessError, OSError, sqlite3.Error),
        radar.open_db(config, ws) as db,
    ):
        return bool(radar.effective_settings(db)["enabled"])
    return True


def _made(store: Path) -> str:
    with suppress(OSError):
        at = os.stat(store / "config")
        return f"{store}\n{at.st_ino} {at.st_mtime_ns}"
    return str(store)


def index(config: paths.HarnessPaths, wanted: set[str]) -> dict[str, list[Path]]:
    here = repositories(config)
    was = kept(config, "first.json")
    ids = {store: was.get(_made(store), "") for store in here}
    if not wanted.issubset(ids.values()):
        ids = dict.fromkeys(here, "")
    found: dict[str, list[Path]] = {}
    for store, main in here.items():
        if not ids[store]:
            with suppress(HarnessError, OSError):
                ids[store] = own_changes.identity(main)
        found.setdefault(ids[store], []).append(main)
    now = {_made(store): ids[store] for store in here}
    if now != was:
        keep(config, "first.json", now)
    return found


def find(
    config: paths.HarnessPaths,
    asked: Mapping[str, Any],
    here: dict[str, list[Path]] | None = None,
) -> Path:
    first, name = asked.get("first"), asked.get("name")
    remotes = asked.get("remotes")
    if (
        not isinstance(first, str)
        or not OID.fullmatch(first)
        or not isinstance(name, str)
        or not isinstance(remotes, list)
    ):
        raise No("the question can't be read")
    theirs = {one for one in cast(list[object], remotes) if isinstance(one, str)}
    same = (index(config, {first}) if here is None else here).get(first)
    if not same:
        raise Chosen(f"{plain(name)} is no project of T3 there")
    if len(same) == 1 and same[0].name == name:
        return same[0]
    paths_ = {f"/{one.partition('/')[2]}" for one in theirs}

    def like(main: Path) -> tuple[bool, bool]:
        with suppress(No, HarnessError, OSError):
            return (
                str(main) in paths_ or bool(theirs & {*about(main)["remotes"]}),
                main.name == name,
            )
        return False, False

    marks = {main: like(main) for main in same}
    best = max(marks.values())
    chosen = [main for main, mark in marks.items() if mark == best]
    if not any(best):
        raise No(
            f"{plain(name)} has the same first commit as {chosen[0].name} there, and neither its name nor its "
            "address"
        )
    if len(chosen) > 1:
        both = " and ".join(str(main) for main in sorted(chosen)[:2])
        raise No(f"{plain(name)} lies there more than once: {both}")
    return chosen[0]
