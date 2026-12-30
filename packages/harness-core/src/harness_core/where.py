import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Iterable, Sequence
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, NoReturn

from harness_core import (
    calm_git,
    credential_text,
    files,
    migration_view,
    own_changes,
    parity,
    paths,
    reach,
    screen,
    waits,
    where_map,
    where_rank,
    where_says,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID
from harness_core.needs import ONE_PROJECT, OTHERS

SHOWN: Final = 20
WHOLE: Final = 3
LINES: Final = 10
NEAR: Final = 2
ALSO: Final = 20
MOST: Final = 9_000
SHOW_LINES: Final = 400
WAIT_S: Final = 90.0
FAR: Final = 150
TOO_MANY: Final = 20 * FAR
LIMIT_S: Final = 900
KEEP_BYTES: Final = 512 * 1024 * 1024
_BEGUN_S: Final = 5.0

HINTS: Final = {
    "where_no_repository": "Git finds no checkout here, and only a program in Git has a map. Go into its folder, or name it with --repo.",
    "where_no_project": "{many} repositories lie in this folder, too many to be one program. Name the one you mean with --repo.",
    "where_not_readable": "Git can't read {repo} ({why}), so there is no answer here. `git -C {repo} status` says more. Name another one with --repo, and that one answers alone.",
    "where_no_commit": "Nobody has made a commit here yet, so there is nothing to make a map of.",
    "where_no_code": "No file here is in a language that is read. Those are Python, TypeScript and JavaScript.{others} Search with `git grep`.",
    "where_no_words": 'Say in a few words what you want to change or find. Words such as "the" and "new" don\'t count.',
    "where_too_many_open": "{many:,} program files here are otherwise than in the last commit. That is too many to read for each question. Search with `git grep`.",
    "where_nothing": "Nothing in this program has one of these words. Say it in other words, or search with `git grep`.",
    "where_no_place": "No place of that name. Without FILE it's looked for in the whole program: harness where --show :NAME",
    "where_being_made": "The first map of this program is being made right now. It takes up to a minute for a large one, once. Ask again then.",
    "where_not_made": "The map of this program could not be made ({why}). Search with `git grep` meanwhile.",
}

COPIED: Final = re.compile(r"(?:^|/)\.(?!github/)[^/]+/")
_NO_PROGRAM: Final = re.compile(
    r"(?:^|/)(?:migrations?|db/migrate|alembic/versions|seeds?|test[-_]?data|snapshots?|third[-_]party|target|Pods)/"
    r"|(?:[._-](?:test|spec)|(?<=[a-z\d])(?:Tests?|Spec))\.\w+$"
)
HALF: Final = 0.5
IN_A_LINE: Final = 90


_EVERYWHERE: Final = frozenset("__init__ index page route routes layout main types utils".split())


class NoAnswer(HarnessError):
    def __init__(self, code: str, **said: str | int) -> None:
        super().__init__(code)
        self.why = HINTS[code].format(**said)
        self.others = str(said.get("others") or "")


class Program(NamedTuple):
    read: int
    others: dict[str, int]
    large: list[str]


class Map(NamedTuple):
    repo: Path
    db: sqlite3.Connection
    commit: str
    changed: dict[str, str]
    gone: int
    of: Program
    sentences: Path
    pending: tuple[str, ...] = ()


class Place(NamedTuple):
    repo: str
    path: str
    name: str
    a: int
    b: int
    doc: str
    uses: list[tuple[str, str, int]]
    used_by: list[tuple[str, str, int]]
    code: str


def _folder(config: paths.HarnessPaths, git: Path) -> Path:
    name = hashlib.sha256(os.fsencode(git)).hexdigest()[:16]
    return config.cache / "where" / name


def _file(folder: Path, commit: str) -> Path:
    return folder / f"{commit}.{where_map.FORM}.db"


def _kept(folder: Path) -> list[Path]:
    found: list[tuple[float, Path]] = []
    for one in folder.glob(f"*.{where_map.FORM}.db"):
        with suppress(OSError):
            found.append((one.stat().st_mtime, one))
    return [one for _, one in sorted(found, reverse=True)]


def _own(repo: Path) -> str:
    ask = ("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    return calm_git.look(repo, *ask, missing=True).decode().strip()


def tip(repo: Path, *, own: str | None = None) -> str:
    lines, _ = own_changes.published(repo, own_changes.lines_of(repo), ())
    if own and (not lines or lines == [own]):
        return own
    ask = ("rev-list", "--no-walk=sorted", "--max-count=1", "--end-of-options")
    found = calm_git.look(repo, *ask, *lines).decode().strip() if lines else _own(repo)
    if not found:
        raise NoAnswer("where_no_commit")
    return found


def lines(around: Sequence[tuple[Path, Path]]) -> dict[Path, str]:
    ends: dict[Path, str] = {}
    for repo, _ in around:
        with asks_git(repo):
            try:
                ends[repo] = tip(repo)
            except NoAnswer as exc:
                if exc.code != "where_no_commit" or len(around) == 1:
                    raise
    return ends


def make(repo: str, folder: str, commit: str) -> None:
    signal.alarm(LIMIT_S)
    at = Path(folder)
    try:
        with files.exclusive_lock(at / "lock", timeout_s=0):
            if not _file(at, commit).exists():
                _make(Path(repo), at, commit)
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            _why(at, exc.code)
    except (OSError, sqlite3.Error, MemoryError) as exc:
        _why(at, type(exc).__name__)
    finally:
        signal.alarm(0)


def _why(folder: Path, why: str) -> NoReturn:
    with suppress(HarnessError):
        files.atomic_write(folder / "why", why.encode())
    sys.exit(1)


def _make(repo: Path, folder: Path, commit: str) -> None:
    for old in folder.glob("*.tmp*"):
        old.unlink(missing_ok=True)
    new = folder / f"{commit}.tmp"
    if (before := _kept(folder)) and not _worn(before[0]):
        shutil.copyfile(before[0], new)
    try:
        with closing(sqlite3.connect(new, isolation_level=None)) as db:
            db.execute("PRAGMA journal_mode=OFF")
            db.execute("PRAGMA synchronous=OFF")
            where_map.make(db, repo, commit)
        with new.open("rb") as done:
            os.fsync(done.fileno())
        new.rename(_file(folder, commit))
    finally:
        new.unlink(missing_ok=True)
    (folder / "why").unlink(missing_ok=True)
    now, left = time.time(), KEEP_BYTES
    keep = {_file(folder, commit)}
    for at in _kept(folder):
        with suppress(FileNotFoundError):
            info = at.stat()
            age = now - info.st_mtime
            if age < 3600 or age < 86400 and info.st_size <= left:
                keep.add(at)
                left -= info.st_size
    for old in folder.glob("*.db"):
        if old not in keep:
            old.unlink(missing_ok=True)
    _forget(folder, repo)


def _worn(at: Path) -> bool:
    try:
        with closing(_reader(at)) as db:
            return where_map.worn(db)
    except sqlite3.Error:
        return True


def _forget(folder: Path, repo: Path) -> None:
    files.atomic_write(folder / "of", os.fsencode(parity.store(repo).resolve()))
    for one in folder.parent.iterdir():
        with suppress(OSError):
            if not os.path.isdir((one / "of").read_bytes()):
                shutil.rmtree(one)


def _begin(repo: Path, folder: Path, commit: str, idle: bool = False) -> subprocess.Popen[bytes] | None:
    mark = folder / "begun"
    if files.lock_is_held(folder / "lock"):
        return None
    try:
        with files.exclusive_lock(folder / "begin", timeout_s=0):
            with suppress(OSError):
                if 0 <= time.time() - mark.stat().st_mtime < _BEGUN_S:
                    return None
            if files.lock_is_held(folder / "lock"):
                return None
            mark.touch(0o600)
            (folder / "why").unlink(missing_ok=True)
            return migration_view.away("from harness_core.where import make; make(*sys.argv[2:])", str(repo), str(folder), commit, idle=idle)
    except OSError as exc:
        raise NoAnswer("where_not_made", why=str(exc.strerror)) from None
    except HarnessError as exc:
        if exc.code == "state_lock_busy":
            return None
        raise NoAnswer("where_not_made", why=str(exc.detail.get("errno", exc.code))) from None


def _wait(repo: Path, folder: Path, commit: str, until: float, idle: bool = False) -> Path:
    at = _file(folder, commit)
    mine: subprocess.Popen[bytes] | None = None

    def ready() -> bool:
        nonlocal mine
        if at.exists():
            return True
        mine = _begin(repo, folder, commit, idle) or mine
        failed = mine and mine.poll()
        with suppress(OSError):
            raise NoAnswer("where_not_made", why=(folder / "why").read_text())
        if failed:
            raise NoAnswer("where_not_made", why="the reason couldn't be written down either, so the disk may be full")
        return False

    if not waits.until(ready, until - time.monotonic()):
        raise NoAnswer("where_being_made")
    return _used(at)


def _used(at: Path) -> Path:
    with suppress(OSError):
        os.utime(at)
    return at


def _nearest(repo: Path, own: str, line: str) -> tuple[str, list[str]]:
    commit, changed = line, _changed(repo, line)
    if len(changed) > FAR and own and own != line:
        left = calm_git.look(repo, "merge-base", own, line, missing=True)
        for one in dict.fromkeys((left.decode().strip(), own)):
            if len(changed) > FAR and one and one != line and len(some := _changed(repo, one)) < len(changed):
                commit, changed = one, some
    if len(changed) > TOO_MANY:
        raise NoAnswer("where_too_many_open", many=len(changed))
    return commit, changed


def _nearby(repo: Path, folder: Path, base: str, line: str) -> tuple[Path, str, list[str]] | None:
    changed_here = None
    if base == line and (at := _file(folder, line)).exists():
        changed_here = _changed(repo, base)
        if len(changed_here) <= FAR:
            return _used(at), line, changed_here
    saved = [at.name.partition(".")[0] for at in _kept(folder)]
    if not saved:
        return None
    local = set(changed_here if changed_here is not None else _changed(repo, base))
    pairs = "".join(f"{one} {base}\n" for one in dict.fromkeys([line, *saved]) if OID.fullmatch(one))
    question = "diff-tree", "--stdin", "--always", "--format=%x00%H", "-r", "--name-only", "--no-renames", "--ignore-submodules=all", "-z"
    raw = calm_git.look(repo, *question, data=pairs.encode())
    files_of: dict[str, set[str]] = {}
    for row in os.fsdecode(raw).strip("\0").split("\0\0"):
        one, _, paths_ = row.partition("\0")
        if one:
            files_of[one] = set(filter(reach.is_code, paths_.removeprefix("\n").split("\0")))
    least = {key: len(local ^ names) for key, names in files_of.items()}
    best, count, build = None, FAR + 1, False
    for one in sorted(least, key=lambda key: -1 if key == line else least[key]):
        if least[one] >= count:
            continue
        names = files_of[one]
        with suppress(HarnessError):
            changed = _changed(repo, one) if local & names else sorted(local | names)
            if len(changed) < count:
                if one == line:
                    if one in saved:
                        return _used(_file(folder, line)), line, changed
                    build = True
                else:
                    best, count = (_file(folder, one), one, changed), len(changed)
    if best:
        if build:
            with suppress(HarnessError):
                _begin(repo, folder, line)
        return _used(best[0]), best[1], best[2]
    return None


def _map(repo: Path, git: Path, own: str, until: float) -> tuple[Path, str, list[str]]:
    folder = _folder(paths.resolve(), git)
    line = tip(repo, own=own)
    if folder.is_dir() and (found := _nearby(repo, folder, own or line, line)):
        return found
    _ready(folder)
    commit, _ = _nearest(repo, own, line)
    at = _wait(repo, folder, commit, until)
    if _own(repo) != own:
        raise HarnessError("where_checkout_changed")
    current, changed = _nearest(repo, own, tip(repo, own=own))
    if current != commit:
        raise HarnessError("where_checkout_changed")
    return at, commit, changed


def _ready(folder: Path) -> None:
    try:
        files.ensure_private_dir(folder, base=paths.resolve().cache)
    except HarnessError as exc:
        raise NoAnswer("where_not_made", why=exc.code) from None


def _changed(repo: Path, commit: str) -> list[str]:
    warned: list[str] = []
    raw = calm_git.look(
        repo,
        "diff",
        "--name-only",
        "--no-renames",
        "--ignore-submodules=all",
        "-z",
        commit,
        "--",
        more={
            "core.trustctime": "true",
            "core.checkStat": "default",
            "core.safecrlf": "false",
        },
        warned=warned,
    )
    names = {os.fsdecode(name) for name in raw.split(b"\0") if name}
    others = calm_git.look(
        repo,
        "ls-files",
        "-v",
        "--cached",
        "--others",
        "--exclude-standard",
        "-z",
        more={"core.untrackedCache": "false"},
        warned=warned,
    )
    if warned:
        raise HarnessError("where_changes_unreadable")
    for row in others.split(b"\0"):
        if row.startswith(b"? "):
            names.add(os.fsdecode(row[2:]))
        elif row and row[:1] in (b"h", b"s", b"S"):
            # Small letters are assume-unchanged, and S is skip-worktree: https://git-scm.com/docs/git-ls-files
            path = os.fsdecode(row[2:])
            if reach.is_code(path) and (row[:1] == b"h" or os.path.lexists(repo / path)):
                names.add(path)
    return sorted(filter(reach.is_code, names))


def _text(at: Path) -> str | None:
    try:
        info = at.lstat()
    except FileNotFoundError, NotADirectoryError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > reach.LARGEST:
        return None
    if at.parent.resolve() != at.parent:
        return None
    with open(os.open(at, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        if not os.path.samestat(info, os.fstat(file.fileno())):
            raise HarnessError("where_file_changed")
        raw = file.read(info.st_size + 1)
        after = at.lstat()
        if (
            not os.path.samestat(info, after)
            or info.st_ctime_ns != after.st_ctime_ns
            or info.st_mtime_ns != after.st_mtime_ns
            or info.st_size != after.st_size
            or len(raw) != info.st_size
        ):
            raise HarnessError("where_file_changed")
        return raw.decode(errors="replace")


def _program(repo: Path, line: bool, commit: str) -> Program:
    read, large = 0, list[str]()
    others: dict[str, int] = {}
    for row in calm_git.look(repo, "ls-tree", "-r", "-l", "-z", commit or not line and _own(repo) or tip(repo)).split(b"\0"):
        said, _, name = row.partition(b"\t")
        path = os.fsdecode(name)
        if not said.startswith(b"100") or reach.is_beside(path) or line and COPIED.search(path):
            continue
        code = reach.is_code(path)
        if code and int(said.split()[-1]) > reach.LARGEST:
            large.append(path)
        elif _NO_PROGRAM.search(path):
            continue
        elif code:
            read += 1
        elif language := OTHERS.get(os.path.splitext(path)[1][1:].lower()):
            others[language] = others.get(language, 0) + 1
    return Program(read, dict(sorted(others.items(), key=lambda row: (-row[1], row[0]))), large)


class _Last(threading.local):
    def __init__(self) -> None:
        self.counts: dict[tuple[Path, Path, str], Program] = {}


_last = _Last()


def readable(around: Iterable[tuple[Path, Path]], share: float = 0.0, line: bool = False, tips: dict[Path, str] | None = None) -> list[Program]:
    all_: list[Program] = []
    counts: dict[tuple[Path, Path, str], Program] = {}
    for repo, git in around:
        with asks_git(repo):
            commit = tips[repo] if tips else ""
            if line or not commit:
                all_.append(_program(repo, line, commit))
                continue
            key = repo, git, commit
            of = counts[key] = _last.counts.get(key) or _program(repo, line, commit)
            all_.append(Program(of.read, of.others.copy(), of.large.copy()))
    if not line:
        _last.counts = counts
    read, unread = sum(one.read for one in all_), sum(_unread(all_).values())
    if unread and read < max(1, share * (read + unread)):
        raise NoAnswer("where_no_code", others=not_read(all_))
    return all_


def _size(at: Path) -> int:
    try:
        return at.lstat().st_size
    except OSError:
        return 0


def repositories(root: Path) -> list[tuple[Path, Path]]:
    found = own_changes.checkouts(root)
    if not found:
        raise NoAnswer("where_no_repository")
    if len(found) > ONE_PROJECT:
        raise NoAnswer("where_no_project", many=len(found))
    return found


@contextmanager
def asks_git(repo: Path) -> Generator[None]:
    try:
        yield
    except NoAnswer:
        raise
    except HarnessError as exc:
        raise NoAnswer("where_not_readable", repo=screen.name(repo.name), why=exc.code) from exc


@contextmanager
def opened(root: Path, wait_s: float = WAIT_S, share: float = 0.0, *, named: bool = False) -> Generator[list[Map]]:
    until = time.monotonic() + wait_s
    around = repositories(root)
    heads: dict[Path, str] = {}
    for repo, _ in around:
        with asks_git(repo):
            heads[repo] = _own(repo)
            if not heads[repo] and parity.stands_on_damaged(repo):
                raise HarnessError("branch_unreadable")
    all_ = readable(around, share, tips=heads)
    found: list[Map] = []
    try:
        for (repo, git), of in zip(around, all_, strict=True):
            with asks_git(repo):
                try:
                    found.append(_one(repo, git, heads[repo], of, until, named))
                except sqlite3.Error, OSError:
                    raise NoAnswer("where_not_made", why="unreadable map") from None
        yield found
    finally:
        for one in found:
            one.db.close()


def _reader(at: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{at.as_uri()}?mode=ro&immutable=1", uri=True)


def _never_ends(what: int, said: str | None, *_: str | None) -> int:
    ends = what == sqlite3.SQLITE_TRANSACTION and said != "BEGIN"
    return sqlite3.SQLITE_DENY if ends else sqlite3.SQLITE_OK


def _own_layer(at: Path) -> sqlite3.Connection:
    try:
        os.close(os.open(at, os.O_RDWR))
    except OSError:
        copy = sqlite3.connect(":memory:", isolation_level=None)
        with closing(_reader(at)) as db:
            db.backup(copy)
        return copy
    db = sqlite3.connect(f"{at.as_uri()}?mode=rw&nolock=1", uri=True, isolation_level=None)
    try:
        db.execute("PRAGMA journal_mode=MEMORY")
        db.execute("PRAGMA cache_spill=OFF")
        db.execute(f"PRAGMA mmap_size={at.stat().st_size}")
        db.execute("BEGIN")
        db.set_authorizer(_never_ends)
    except BaseException:
        db.close()
        raise
    return db


def _one(repo: Path, git: Path, own: str, of: Program, until: float, named: bool) -> Map:
    at, commit, changed = _map(repo, git, own, until)
    try:
        db = _own_layer(at) if changed and not named else _reader(at)
    except sqlite3.OperationalError, FileNotFoundError:
        at, commit, changed = _map(repo, git, own, until)
        db = _own_layer(at) if changed and not named else _reader(at)
    try:
        about = dict(db.execute("SELECT name, said FROM about"))
        if about.get("commit") != commit or about.get("form") != where_map.FORM:
            raise NoAnswer("where_not_made", why="wrong commit or map format")
        try:
            texts = {path: _text(repo / path) for path in changed}
        except OSError:
            raise HarnessError("where_file_unreadable") from None
        there = {path: text for path, text in texts.items() if text is not None}
        if changed and not named:
            where_map.replace(
                db,
                changed,
                ((path, "", text) for path, text in there.items()),
                checkout=(repo, git, own, commit),
            )
        large = [path for path in sorted({*of.large, *changed}) if _size(repo / path) > reach.LARGEST]
        return Map(repo, db, commit, there, len(texts) - len(there), of._replace(large=large), at.parent / "sentences.sqlite3", tuple(changed) if named else ())
    except BaseException:
        db.close()
        raise


@contextmanager
def of_the_line(root: Path, wait_s: float, idle: bool = False, *, pinned: Sequence[tuple[Path, Path, str]] = (), share: float = 0.0) -> Generator[list[Map]]:
    found: list[Map] = []
    until = time.monotonic() + wait_s
    around = [(repo, git) for repo, git, _ in pinned] if pinned else repositories(root)
    tips = {repo: tip_ for repo, _, tip_ in pinned}
    all_ = readable(around, share, line=True, tips=tips)
    try:
        for (repo, git), of in zip(around, all_, strict=True):
            with asks_git(repo):
                folder, commit = (
                    _folder(paths.resolve(), git),
                    tips.get(repo) or tip(repo),
                )
            _ready(folder)
            found.append(Map(repo, _reader(_wait(repo, folder, commit, until, idle)), commit, {}, 0, of, folder / "sentences.sqlite3"))
        yield found
    finally:
        for one in found:
            one.db.close()


def _code(one: Map, wanted: Sequence[tuple[str, int, int]]) -> list[str]:
    blobs = dict(one.db.execute(f"SELECT path, blob FROM files WHERE path IN ({','.join('?' * len(wanted))})", [path for path, _, _ in wanted]))
    texts = dict(reach.texts(one.repo, [(path, blob) for path, blob in blobs.items() if blob]))
    texts |= {path: one.changed[path] for path in blobs.keys() & one.changed.keys()}
    lines = {path: text.split("\n") for path, text in texts.items()}
    said: list[str] = []
    for path, a, b in wanted:
        some = "\n".join(lines.get(path, [])[a - 1 : b])
        some = credential_text.without(some, credential_text.in_code(some))
        said.append("".join(c for c in some if c.isprintable() or c in "\n\t"))
    return said


def _around(db: sqlite3.Connection, ids: Iterable[int], most: int) -> dict[tuple[int, str], list[tuple[str, str, int]]]:
    db.execute("CREATE TEMP TABLE IF NOT EXISTS shown(id INTEGER PRIMARY KEY)")
    db.execute("DELETE FROM shown")
    db.execute(
        "INSERT OR IGNORE INTO shown SELECT value FROM json_each(?)",
        (json.dumps(list(ids)),),
    )
    found: dict[tuple[int, str], list[tuple[str, str, int]]] = {}
    for how, i, path, name, a in db.execute(
        "SELECT how, i, f.path, p.name, p.a FROM ("
        "SELECT 'uses' AS how, a.id AS i, b.id AS j, n.used AS much FROM shown s CROSS JOIN places a ON a.id = s.id CROSS JOIN uses u ON u.place = a.id"
        f" CROSS JOIN names n ON n.id = u.name AND n.defined > 0 CROSS JOIN places b ON b.last = n.id WHERE a.id <> b.id AND {where_map.SURE}"
        " UNION ALL SELECT 'used_by', b.id, a.id, (SELECT count(*) FROM uses o WHERE o.place = a.id) FROM shown s CROSS JOIN places b ON b.id = s.id"
        f" CROSS JOIN names n ON n.id = b.last CROSS JOIN uses u ON u.name = n.id CROSS JOIN places a ON a.id = u.place WHERE a.id <> b.id AND {where_map.SURE}"
        ") JOIN places p ON p.id = j JOIN files f ON f.id = p.file ORDER BY much, f.path, p.a, p.name"
    ):
        row = found.setdefault((i, how), [])
        if len(row) < most and (path, name, a) not in row:
            row.append((path, name, a))
    return found


def _places(maps: Sequence[Map], hits: Sequence[tuple[int, int]], code: int, near: int) -> list[Place]:
    found: dict[tuple[int, int], Place] = {}
    first = set(hits[:code])
    for n, one in enumerate(maps):
        ids = [i for m, i in hits if m == n]
        if not ids:
            continue
        repo = one.repo.name if len(maps) > 1 else ""
        around = _around(one.db, ids, near)
        rows = one.db.execute(
            f"SELECT p.id, f.path, p.name, p.a, p.b, p.source FROM places p JOIN files f ON f.id = p.file WHERE p.id IN ({','.join('?' * len(ids))})", ids
        ).fetchall()
        shown = [(path, a, b) for i, path, _, a, b, _ in rows if (n, i) in first]
        lines = dict(zip(shown, _code(one, shown), strict=True))
        docs = where_says.lookup(one.sentences, {(p, name): source for _, p, name, _, _, source in rows}, note=True)
        for i, path, name, a, b, _ in rows:
            doc = docs.get((path, name), "")
            uses, used_by = (around.get((i, how), []) for how in ("uses", "used_by"))
            found[n, i] = Place(repo, path, name, a, b, doc, uses, used_by, lines.get((path, a, b), ""))
    return [found[hit] for hit in hits]


def look(maps: Sequence[Map], *wishes: str) -> tuple[list[Place], list[str]]:
    if not (wishes := tuple(filter(where_rank.words, wishes))):
        raise NoAnswer("where_no_words")
    if not any(one.db.execute("SELECT 1 FROM places LIMIT 1").fetchone() for one in maps):
        raise NoAnswer("where_no_code", others=not_read([one.of for one in maps]))
    hits = where_rank.together([one.db for one in maps], wishes, SHOWN + 200)
    if not hits:
        raise NoAnswer("where_nothing")
    here = {(hit.map, hit.file) for hit in hits[:SHOWN]}
    more = [at for at in dict.fromkeys((hit.map, hit.file) for hit in hits[SHOWN:]) if at not in here][:ALSO]
    # harness: allow-loop-io the few further files, `ALSO` at most
    also = [(maps[n].repo.name if len(maps) > 1 else "", maps[n].db.execute("SELECT path FROM files WHERE id = ?", (f,)).fetchone()[0]) for n, f in more]
    return _places(maps, [(hit.map, hit.place) for hit in hits[:SHOWN]], WHOLE, NEAR), ["/".join(filter(None, one)) for one in also]


def _unread(all_: Iterable[Program]) -> dict[str, int]:
    left: dict[str, int] = {}
    for one in all_:
        for language, many in one.others.items():
            left[language] = left.get(language, 0) + many
    return left


def not_read(all_: Sequence[Program]) -> str:
    read = sum(one.read for one in all_)
    much = [f"{many:,} files in {name}" for name, many in _unread(all_).items() if many > 0.1 * read]
    return f" Not read: {', '.join(much)}." if much else ""


def _mostly_unread(maps: Sequence[Map]) -> str:
    all_ = [one.of for one in maps]
    if sum(_unread(all_).values()) <= sum(one.read for one in all_):
        return ""
    return f"Careful, most of this program is in other languages.{not_read(all_)} So the right place may not be among these.\n"


def callers(one: Map, wanted: set[tuple[str, str]]) -> dict[tuple[str, str], list[tuple[str, str, int]]]:
    query = "SELECT f.path,p.name,p.id FROM places p JOIN files f ON f.id=p.file WHERE f.path IN (SELECT value FROM json_each(?))"
    ids = {i: (path, name) for path, name, i in one.db.execute(query, (json.dumps([p for p, _ in wanted]),)) if (path, name) in wanted}
    return {ids[i]: uses for (i, how), uses in _around(one.db, ids, 2).items() if how == "used_by"}


def _path(one: Place) -> str:
    return screen.name(f"{one.repo}/{one.path}" if one.repo else one.path)


def _short(path: str) -> str:
    *_, folder, file = ("", *path.split("/"))
    return screen.name(f"{folder}/{file}" if file.partition(".")[0] in _EVERYWHERE and folder else file)


def in_a_line(one: Place, letters: int = IN_A_LINE) -> str:
    does = one.doc or ", ".join(f"{name} ({_short(path)})" for path, name, _ in one.used_by[:2])
    says = f"{'' if one.doc else 'used by '}{does}" if does else ""
    return f"{_path(one)}:{one.a} {screen.name(one.name)}{f': {screen.line(says, letters)}' if says and letters else ''}"


def _near(one: Place, most: int) -> str:
    said = ""
    for how, rows in (("used by", one.used_by), ("uses", one.uses)):
        if rows:
            some = (f"{screen.name(name)} ({'' if path == one.path else _short(path)}:{a})" for path, name, a in rows[:most])
            said += f"\n    {how}: {', '.join(some)}"
            if not one.name and len(rows) > most:
                said += f"\n    {how} {len(rows) - most:,} more, and --json has them"
    return said


def _entry(n: int, one: Place) -> str:
    said = f"{n:2}. {one.a}-{one.b} {screen.name(one.name)}"
    if not one.code and (doc := screen.line(one.doc, 150)):
        said += f" — {doc}"
    said += _near(one, NEAR)
    if one.code:
        lines = [line[:200] for line in one.code.split("\n")]
        said += "\n" + "\n".join(lines[:LINES])
        if len(lines) > LINES:
            said += f"\n    … {len(lines) - LINES} more lines"
    return said


def text(maps: Sequence[Map], found: Sequence[Place], also: Sequence[str], above: str = "", root: Path | None = None) -> str:
    careful = _mostly_unread(maps)
    if careful:
        found = [one._replace(code="") for one in found]
    first = f"{careful}The places that fit best, 1 is the likeliest. `harness where --show FILE:NAME` shows one whole, with everything that uses it."
    if above:
        first = f"{above.format(' and '.join(_commits(maps)))}\n{first}"
    if root and (on := _on_ways(root, found)):
        first += "\nThey lie on " + "\nand on ".join(on)
    more = [f"Perhaps also in: {', '.join(map(screen.name, also))}"] if also else []
    end = "\n".join([*more, *_notes(maps, not above)])
    left = MOST - len(first) - len(end) - 2
    rows: dict[str, list[str]] = {}
    for n, one in enumerate(found, 1):
        path, row = _path(one), _entry(n, one)
        left -= len(row) + 1 + (len(path) + 1) * (path not in rows)
        if left < 0:
            break
        rows.setdefault(path, []).append(row)
    return "\n".join([first, *(line for path, some in rows.items() for line in (path, *some)), end])


def at(one: Place) -> str:
    return f"{f'{one.repo}/' if one.repo else ''}{one.path}:{one.name}"


def _on_ways(root: Path, found: Sequence[Place]) -> list[str]:
    from harness_core import ways_found

    some = ways_found.lie_on(root, [at(one) for one in found], ranked=True)
    return [f"{one.said} (place{'s' * (len(one.places) > 1)} {', '.join(str(n + 1) for n in one.places[:8])})" for one in some]


def _commits(maps: Sequence[Map]) -> list[str]:
    said: list[str] = []
    for one in maps:
        of = f" of {screen.name(one.repo.name)}" if len(maps) > 1 else ""
        here = len(one.changed) + one.gone
        more = (
            f", and the {here} files that are otherwise in this checkout"
            if here > 1
            else ", and the one file that is otherwise in this checkout"
            if here
            else ""
        )
        said.append(f"commit {one.commit[:9]}{of}{more}")
    return said


def _notes(maps: Sequence[Map], commits: bool) -> list[str]:
    said = [f"From {one}." for one in _commits(maps)] if commits else []
    if large := [path for one in maps for path in one.of.large]:
        said.append(f"Too large to be read: {screen.named(large)}.")
    return [*said, *filter(None, [not_read([one.of for one in maps]).strip()])]


def data(maps: Sequence[Map], found: Sequence[Place], also: Sequence[str] = ()) -> dict[str, Any]:
    def row(one: Place) -> dict[str, Any]:
        near = {how: [{"path": path, "name": name, "line": a} for path, name, a in rows] for how, rows in (("uses", one.uses), ("used_by", one.used_by))}
        return {"repo": one.repo, "path": one.path, "name": one.name, "lines": [one.a, one.b], "says": one.doc, **near, "code": one.code}

    of = [
        {
            "repo": one.repo.name,
            "commit": one.commit,
            "changed_here": sorted(one.changed),
            "gone_here": one.gone,
            "not_read": one.of.others,
            "too_large": one.of.large,
        }
        for one in maps
    ]
    return {"maps": of, "places": [row(one) for one in found], "also": list(also)}


def _file_place(maps: Sequence[Map], path: str) -> Place:
    from harness_core import where_steps

    repo = ""
    if len(maps) > 1:
        repo, _, path = path.partition("/")
        maps = [one for one in maps if one.repo.name == repo]
    if len(maps) != 1 or not path or COPIED.search(path):
        raise NoAnswer("where_no_place")
    [one] = maps
    users = one.db.execute(
        "SELECT f.path, p.name, p.a FROM names n JOIN through x ON x.of = n.id AND x.name = 0"
        " JOIN places p ON p.id = x.place JOIN files f ON f.id = p.file WHERE n.name = ? AND f.path <> n.name ORDER BY f.path, p.a",
        (path,),
    ).fetchall()
    row = one.db.execute(
        "SELECT id, lines, exports FROM files WHERE path = ? AND (? OR EXISTS (SELECT 1 FROM does WHERE place = -files.id))",
        (path, bool(users)),
    ).fetchone()
    if not row:
        raise NoAnswer("where_no_place")
    file, lines, exports = row
    [code] = _code(one, [(path, 1, lines)])
    if not code:
        raise NoAnswer("where_no_place")
    doc = where_says.lookup(one.sentences, {(path, ""): exports}, note=True).get((path, ""), "")
    uses = where_steps.file_uses(one.db, file, (path, lines, exports))
    return Place(repo, path, "", 1, lines, doc, uses, users, code)


def show(maps: Sequence[Map], said: str) -> list[Place]:
    path, colon, name = said.rpartition(":")
    path = path.removeprefix("./") if colon else ""
    if colon and not name:
        return [_file_place(maps, path)]
    hits: list[tuple[int, int]] = []
    for n, one in enumerate(maps):
        at = path.removeprefix(f"{one.repo.name}/") if len(maps) > 1 else path
        rows = one.db.execute(
            "SELECT p.id FROM names n JOIN places p ON p.last = n.id JOIN files f ON f.id = p.file"
            " WHERE n.name = ?1 AND (p.name = ?2 OR ?1 = ?2) AND (?3 = '' OR f.path = ?3 OR f.path LIKE '%/' || ?3)"
            " ORDER BY f.path = ?3 DESC, p.name = ?2 DESC, p.id LIMIT 3",
            (name.rpartition(".")[2], name, at),
        )
        hits += [(n, i) for (i,) in rows]
    if not hits:
        raise NoAnswer("where_no_place")
    return _places(maps, hits[:3], 3, 60)


def shown(found: Sequence[Place]) -> str:
    said: list[str] = []
    for one in found:
        lines = one.code.split("\n")
        more = len(lines) - SHOW_LINES
        rest = f"\n… {more} more lines, from line {one.a + SHOW_LINES} on" if more > 0 else ""
        name = screen.name(one.name) if one.name else "whole file"
        said.append(f"{_path(one)}:{one.a}-{one.b} {name}{_near(one, 60)}\n" + "\n".join(lines[:SHOW_LINES]) + rest)
    return "\n\n".join(said)


def parts(root: Path) -> dict[str, Any]:
    from harness_core import where_picture

    return where_picture.parts(root)


def working(root: Path) -> list[dict[str, Any]]:
    from harness_core import where_picture

    return where_picture.working(root)


def ways_at(root: Path, at: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    from harness_core import ways_found

    return ways_found.ways_at(root, at)


def places(root: Path, wishes: Sequence[str], above: str, wait_s: float = 5.0) -> str:
    try:
        with opened(root, wait_s, HALF) as maps:
            return text(maps, *look(maps, *wishes), above, root)
    except HarnessError, OSError, sqlite3.Error, ValueError, LookupError, RecursionError, MemoryError:
        return ""
