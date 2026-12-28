"""One place for the commits of all machines: which machine it is, who may talk to it, and what a commit is called there.

The place is the machine with `commits = true` in `[machines.NAME]` of host.toml. Each commit lies there in the root
checkout of the same project, under a name below `refs/shared`, so it is in nobody's list of branches.

Nothing is pushed. Whoever has something new opens a line to the place and offers its repository for reading, and the place
fetches from it. So the check of every push stays as it is, and knows no exception. The way out is `place`. It takes no
address: it knows only what is in `[machines]`, and one that is also in `[helpers]` is refused.

Who has come is known by a secret, and not by a name or an address that somebody says. The place leaves it on each of its
machines, over a line that it has opened itself, so nobody else can get it. That is against mistakes and against a machine
that takes itself for another one. Whoever has a shell at the place needs no harness to read a repository.
"""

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
"""All that ever leaves a machine, and what it is called there. It says what goes, and never what stays: T3's own names hold
files that nobody has looked at."""
# What Git allows in a name. It goes line by line to Git, and into text that agents read.
_FINE: Final = re.compile(r"[^\x00-\x20\x7f~^:?*\[\\\\]+")
_NOT: Final = re.compile(r"\.\.|@\{|//|/\.|\.lock(/|$)|[./]$|^/")
_OVER: Final = re.compile(r"(\d{8}T\d{6}Z)-([0-9a-f]{12})")
_STAMP: Final = "%Y%m%dT%H%M%SZ"

ANSWER_S: Final = 20.0
LARGEST: Final = 16 << 20
_MARK: Final = b"harness-commits "
"""Before each line that one end says to the other. What a login prints there has no such beginning."""
_MINE: Final = "secret.json"
_THEIRS: Final = "secrets.json"
_HEX: Final = re.compile(r"[0-9a-f]{64}")
JUST_S: Final = 20.0
"""How long a secret counts as just left. By then each visit that came without it has come again. Shorter than the time after
which a repository goes again by itself, so whoever has really lost it gets another one there."""
NO_NAME: Final = "this machine doesn't know yet what the others call it. It does once another one has met it, see `harness radar`"


class No(ValueError):
    """Why nothing comes of it, in words for a person."""


class Later(No):
    """The same try can go well in a moment. Every other reason stays until somebody changes something."""


class Away(Later):
    """The place did not answer, or can't see who has come. That says nothing about the repository."""


class Again(Later):
    """The secret has just been left on the machine that has come. The same try goes well at once."""


class Meant(No):
    """It can't be otherwise, or needs not be. So nobody has to do anything."""


class Chosen(Meant):
    """Somebody has decided it by a setting. Whether that is still meant is asked once (`late`)."""


_KINDS: Final = {"later": Later, "away": Away, "again": Again, "meant": Meant, "chosen": Chosen}  # fmt: skip


def refusal(no: No) -> Row:
    """What the place says instead of an answer."""
    return {"no": str(no), "kind": type(no).__name__.lower()}


def refused(name: str, said: Row) -> No | None:
    """The same at the other end, if the place `name` has refused."""
    if "no" not in said:
        return None
    return _KINDS.get(str(said.get("kind")), No)(f"{name} says: {plain(said['no'])}")


# --- names ------------------------------------------------------------------------------------------------------------


class Name(NamedTuple):
    """What a commit is called at the place. A branch can have slashes in it, so nobody else takes such a name apart."""

    machine: str
    kind: str
    # The branch, or the checkout whose open work it is.
    rest: str
    # For what a branch had before: since when that is over, and the first 12 digits of the commit.
    over: str = ""

    def __str__(self) -> str:
        if self.over:
            return "/".join((AREA, self.machine, BEFORE, *self[1:]))
        return "/".join((AREA, *self[:3]))

    def was(self, commit: str, now: float) -> Name:
        """The name for what this one had until now. The place gives it, so only its own clock counts."""
        stamp = time.strftime(_STAMP, time.gmtime(now))
        return self._replace(over=f"{stamp}-{commit[:12]}")

    @property
    def since(self) -> float:
        """When it was over, in seconds. Nothing for a name that still holds."""
        if not self.over:
            return 0.0
        with suppress(ValueError):
            then = time.strptime(self.over.partition("-")[0], _STAMP)
            return float(calendar.timegm(then))
        # Nobody here has written such a time.
        return 0.0


def named(ref: str) -> Name | None:
    """What stands behind a name at the place. None for every other name, and for one that nobody here has made."""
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
    """Names of a repository with their commits, and those that nobody can rely on: the name is damaged, or its commit is
    missing. `doubt` says so if Git can't even name them all. Then a name that is missing is not known to be gone."""

    good: dict[str, str]
    damaged: set[str]
    doubt: str


def listed(repo: Path, *below: str, decides: bool = False) -> Listed:
    """All names below these. Whoever `decides` something by a name that is not there says so."""
    warned: list[str] = []
    form = "--format=%(objectname) %(refname)"
    raw = parity.read(repo, "for-each-ref", form, *below, warned=warned)
    # Only where Git ends a line. A name can have other signs in it that count as the end of one.
    rows = (row.partition(" ") for row in os.fsdecode(raw).split("\n") if row)
    found = damaged_names.standing({ref: oid for oid, _, ref in rows}, warned)
    ways = damaged_names.ways(repo, warned, found, decides=decides, asked=below)
    rest = ways.pop(damaged_names.REST, None)
    here = {*own_changes.here(repo, {*found.values()})}
    good = {ref: oid for ref, oid in found.items() if oid in here}
    left = {ref for ref in ways if ref.startswith(below)}
    return Listed(good, left | (found.keys() - good.keys()), rest.said if rest else "")


def local(ref: str) -> tuple[str, str] | None:
    """The kind and the rest of a name on the machine that has made it, if it is one that goes."""
    for begins, kind in GOES.items():
        if ref.startswith(begins):
            return kind, ref.removeprefix(begins)
    return None


def goes(ref: str) -> bool:
    """Whether a name on this machine can be one at the place. Git allows more: signs that nobody sees, and bytes that are no
    text."""
    kind = local(ref)
    return bool(kind and named(str(Name("x", *kind))))


# --- the way out ------------------------------------------------------------------------------------------------------


TWO_WAYS: Final = "commits_two_ways"


class Place(NamedTuple):
    name: str
    there: Machine
    # Whether it is this machine itself.
    here: bool


def place(config: paths.HarnessPaths) -> Place | None:
    """Where the commits of all machines lie, and how to get there. None if nobody has set it on this machine."""
    if "machines" not in host.settings(config):
        return None
    known = machines.load(config)
    return _at(config, known, name) if (name := machines.keeper(known)) else None


def ways(config: paths.HarnessPaths) -> list[str]:
    """Where what is made on this machine is to go by the settings: to the place for all, if that is another one. `copy` counts
    only at the place itself, and where none is named. So one file can be the same on all machines."""
    if "machines" not in host.settings(config):
        return []
    known = machines.load(config)
    keeper = machines.keeper(known)
    if keeper and keeper != neighbours.name_here(config.state):
        return [keeper]
    return [name for name, row in known.items() if row.get(machines.COPY)]


def goal(config: paths.HarnessPaths) -> Place | None:
    """The machine that gets what is made here. None if there is none, or as long as this one doesn't know its own name: then
    it can be the place itself.

    If `copy` names not exactly one other machine, nobody knows which is meant. Then nothing goes, and it is said."""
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
    """Open a line to another machine and start `harness commits WORD` there, or another command of ours that two machines
    speak through. Read and write it only with `say` and `hear`, and end it with `finish_group`. What ssh complains of goes
    to `errors`."""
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
    """The next line of the other end. It reads no byte more than that, because Git may speak right after it."""
    line = bytearray()
    size = 0
    while one := os.read(fd, 1):
        size += 1
        if size > LARGEST:
            raise No("its answer is too long")
        if one != b"\n":
            line += one
            continue
        # A login can print something without ending its line.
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
    """What comes right after a line, as it is."""
    data = bytearray()
    while len(data) < size:
        if not (some := os.read(fd, min(size - len(data), 1 << 20))):
            raise No("the line broke off")
        data += some
    return bytes(data)


def plain(said: object) -> str:
    """What another machine has said, as it may stand in a line that people and agents read. A secret is taken out."""
    return screen.line(said)


_ENDS: Final = {
    2: "its harness is too old for this",
    126: "its harness can't be started",
    127: "no harness there",
    255: "no connection",
}


def ended(code: int | None) -> str:
    """Why a line has ended without an answer."""
    return _ENDS.get(code or 0, f"its harness ended with {code}")


def broke(line: subprocess.Popen[bytes], exc: Exception) -> str:
    """Why nothing more came on a line."""
    with suppress(subprocess.TimeoutExpired):
        if (code := line.wait(2)) > 0:
            return ended(code)
    return str(exc) if isinstance(exc, No) else "the line broke off"


# --- who has come -----------------------------------------------------------------------------------------------------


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
    """Change what is kept, with nobody else in between."""
    files.ensure_private_dir(file(config, name).parent, base=config.state)
    files.update_state(
        file(config, name), lambda said: fn(said if isinstance(said, dict) else {})
    )


@lru_cache(1)
def _boot() -> str:
    """A number that this machine has made up when it was started. No other one has it, not even one with a copy of its disk."""
    with suppress(OSError):
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    with suppress(OSError, subprocess.SubprocessError):
        asked = ("/usr/sbin/sysctl", "-n", "kern.bootsessionuuid")
        return subprocess.run(
            asked, capture_output=True, text=True, timeout=ANSWER_S
        ).stdout.strip()
    return ""


def me(config: paths.HarnessPaths) -> Row:
    """Who this machine is, for `who` in the first line to the place. There is a secret in it, so it is never printed, kept
    or passed on.

    The secret counts only until the machine is started anew. So one that was copied along with a disk, or came back with a
    backup, is none, and the place leaves a new one."""
    if not (name := neighbours.name_here(config.state)):
        raise Away(NO_NAME)
    held = kept(config, _MINE)
    good = bool(_boot()) and held.get("boot") == _boot()
    return {"name": name, "secret": held.get("secret", "") if good else ""}


def hold(config: paths.HarnessPaths) -> int:
    """`harness commits secret`, which the place starts on this machine: keep what it leaves here."""
    secret = hear(0).get("secret")
    good = isinstance(secret, str) and bool(_HEX.fullmatch(secret) and _boot())
    if good:
        keep(config, _MINE, {"boot": _boot(), "secret": secret})
    say(1, {"held": good})
    return 0


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def caller(config: paths.HarnessPaths, asked: Row) -> str:
    """The name of the machine that has come, as it is called in `[machines]` here. `asked` is its first line.

    One that shows no secret, or not the last one, gets a new one over a line that this machine opens to that name. Then it
    comes again. So whoever takes the name of another one gets nothing, and a new machine takes the place of the old one as
    soon as its name leads to it."""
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
        # Another visit can have come a moment ago, also without one. What was left for it then is for this one too: a second
        # one would take the first one away from it, and so on.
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
        # Not in the command: everybody on a machine can read those.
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


# --- the same repository on the other machine -------------------------------------------------------------------------


def _short(url: str) -> str:
    """The host and the path of an address, without a login. Two ways to write it are the same."""
    if "://" in url:
        url = url.partition("://")[2]
    elif ":" in url.partition("/")[0]:
        url = url.replace(":", "/", 1)
    host, _, path = url.partition("/")
    host = host.rpartition("@")[2].partition(":")[0].lower()
    return f"{host}/{path.strip('/').removesuffix('.git')}"


def addresses(repo: Path) -> list[tuple[str, str]]:
    """The configured fetch addresses, in order. Only their short forms or digests may leave this machine."""
    raw = parity.read(
        repo, "config", "--get-regexp", r"^remote\..*\.url$", missing=True
    )
    return [
        (key.removeprefix("remote.").removesuffix(".url"), url)
        for key, _, url in (row.partition(" ") for row in os.fsdecode(raw).splitlines())
    ]


def about(repo: Path, urls: list[tuple[str, str]] | None = None) -> Row:
    """What one machine says of a repository, so that another one finds the same there. It is the same from every worktree:
    `find` compares the name with that of a main checkout, and T3 calls the folder of a thread as it likes."""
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
    """The machines that may have this repository by the settings here, for whoever passes its commits on."""
    return [x for x in machines.load(config) if machines.may_have(config, x, main)]


def note_others(config: paths.HarnessPaths, main: Path, who: str, said: object) -> None:
    given = cast(list[object], said) if isinstance(said, list) else []
    names: list[files.JSON] = [one for one in given if isinstance(one, str)]
    key = f"{main}\n{who}"
    if kept(config, "others.json").get(key) != names:
        change(config, "others.json", lambda known: {**known, key: names})


def may_go(config: paths.HarnessPaths, main: Path, name: Name, to: str) -> bool:
    """Whether what one machine has sent may go on to another one. The settings of the one that made it say so, because
    only that one knows whose code it is. For what this machine has made itself its own settings count."""
    if name.machine == to:
        return True
    if name.machine == neighbours.name_here(config.state):
        return machines.may_have(config, to, main)
    return to in kept(config, "others.json").get(f"{main}\n{name.machine}", ())


def published(main: Path) -> list[str]:
    """Where the published lines of a repository stand here: the same ones as for who works where."""
    return own_changes.published(main, own_changes.lines_of(main), ())[1]


def line_names(repo: Path) -> set[str]:
    """Only the named lines, including a parity override. Another machine's main is not a publication."""
    names = set(own_changes.lines_of(repo))
    with suppress(HarnessError, OSError):
        other = parity.line_override(parity.policy(repo), repo.name)
        if other:
            names.add(parity.REMOTE + other.removeprefix(parity.REMOTE))
    return {
        ref for ref in names if not ref.endswith("/HEAD") and goes("refs/heads/" + ref)
    }


def tracking(repo: Path, *patterns: str) -> dict[str, str]:
    """Remote names or their twins. A symbolic name belongs to somebody else, and never serves as a published tip."""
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
    """The last move of each existing line here, or the moves that match anywhere in the log at the place.

    A copy can be days behind. Only a digest of the address, name and log entry crosses the line.
    """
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
            # harness: allow-loop-io only the published lines with an existing name, never all branches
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
    """For each named line, its current number, how far ahead it is of its counterpart and how far behind."""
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
    """The repositories of T3's projects here: the main checkout of each, by the folder where Git keeps it.

    A project in which somebody has switched off the radar is left out, and nothing in it is read. One that can't be read
    is missing, and hides none of the others."""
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
    """The folder of a repository, and when its settings were written. Somebody can have put another one in its place."""
    with suppress(OSError):
        at = os.stat(store / "config")
        return f"{store}\n{at.st_ino} {at.st_mtime_ns}"
    return str(store)


def index(config: paths.HarnessPaths, wanted: set[str]) -> dict[str, list[Path]]:
    """Read the projects once for a whole visit, even when several lie in one project folder."""
    here = repositories(config)
    was = kept(config, "first.json")
    ids = {store: was.get(_made(store), "") for store in here}
    if not wanted.issubset(ids.values()):
        # A first commit may be another one since.
        ids = dict.fromkeys(here, "")
    found: dict[str, list[Path]] = {}
    for store, main in here.items():
        if not ids[store]:
            with suppress(HarnessError, OSError):
                # harness: allow-loop-io once for each repository that is new, or for all if one is missing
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
    """The main checkout of a repository that another machine has described with `about`. `No` says why there is none.

    The first commit alone is not enough: a fork has the same one, and a project can lie here twice."""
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
    # What is said of an address there may name this very folder.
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
