"""Where a wish belongs: the places of a program that a few words are about, with their code, who uses them and what they use.

There is one map (`where_map`) for each program and commit of its main line on a machine, outside every checkout. The first who
asks has it made by a process of its own, so nobody's time limit cuts it off, and it gets its name only when it is whole. Everybody
else waits for that one, or takes the newest that is there. Either way what this checkout has otherwise than the map, open files too,
is read at the moment of the question and replaces those files in the answer. So an older map never makes an answer old, and nobody
has to watch files. What can't be answered is said in a sentence (`HINTS`)."""

import hashlib
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import time
from collections.abc import Generator, Iterable, Sequence
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any, Final, NamedTuple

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
    where_map,
    where_rank,
)
from harness_core.errors import HarnessError

SHOWN: Final = 20
WHOLE: Final = 3
"""So many of the first ones come with their code, and of each so many lines."""
LINES: Final = 10
NEAR: Final = 2
ALSO: Final = 20
"""More code and more neighbours push the last places out of the answer. On 130 real orders this much of each showed 36 % of the
changed files, and twice as much code and twice as many neighbours with 8 further files 29 %, in more letters."""
MOST: Final = 9_000
"""So many letters an answer has at most. Of such text a provider counts 2.6 to 2.9 to a token, so that is less than 3,500."""
SHOW_LINES: Final = 400
WAIT_S: Final = 90.0
"""So long somebody waits for the first map of a program. The largest one here, 58,000 places, takes half a minute."""
FAR: Final = 150
"""A checkout with more files that are otherwise than in a commit gets the map of a nearer one. To read so many again takes about a
second."""
TOO_MANY: Final = 20 * FAR
ONE_PROJECT: Final = 12
"""A folder with more repositories than this is no project, but a place where many lie side by side."""
LIMIT_S: Final = 900
KEPT: Final = 2
_BEGUN_S: Final = 5.0
"""A process that was started so long ago holds the lock, or it has come to nothing."""

HINTS: Final = {
    "where_no_repository": "Git finds no checkout here, and only a program in Git has a map. Go into its folder, or name it with --repo.",
    "where_no_project": "{many} repositories lie in this folder, too many to be one program. Name the one you mean with --repo.",
    "where_not_readable": "Git can't read {repo} ({why}), so there is no answer here. `git -C {repo} status` says more.",
    "where_no_commit": "Nobody has made a commit here yet, so there is nothing to make a map of.",
    "where_no_code": "No file here is in a language that is read. Those are Python, TypeScript and JavaScript.{others} Search with `git grep`.",
    "where_no_words": 'Say in a few words what you want to change or find. Words such as "the" and "new" don\'t count.',
    "where_too_many_open": "{many:,} program files here are otherwise than in the last commit. That is too many to read for each question. Search with `git grep`.",
    "where_nothing": "Nothing in this program has one of these words. Say it in other words, or search with `git grep`.",
    "where_no_place": "No place of that name. Without FILE it's looked for in the whole program: harness where --show :NAME",
    "where_being_made": "The first map of this program is being made right now. It takes up to a minute for a large one, once. Ask again then.",
    "where_not_made": "The map of this program could not be made ({why}). Search with `git grep` meanwhile.",
}
"""What somebody can do, for each time there is no answer."""

_OTHERS: Final = {
    **{"go": "Go", "rs": "Rust", "java": "Java", "kt": "Kotlin", "swift": "Swift"},
    **{"rb": "Ruby", "php": "PHP", "cs": "C#", "c": "C", "h": "C", "cc": "C++"},
    **{"cpp": "C++", "hpp": "C++", "m": "Objective-C", "scala": "Scala", "dart": "Dart"},
    **{"vue": "Vue", "svelte": "Svelte", "sql": "SQL", "sh": "shell", "ex": "Elixir"},
}  # fmt: skip


_EVERYWHERE: Final = frozenset(
    "__init__ index page route routes layout main types utils".split()
)
"""Every folder can have a file with one of these names."""


class NoAnswer(HarnessError):
    """There is none, and `why` says it to whoever has asked."""

    def __init__(self, code: str, **said: str | int) -> None:
        super().__init__(code)
        self.why = HINTS[code].format(**said)


class Map(NamedTuple):
    """The map of one repository as the asker has it: that of a commit, with their own files on top."""

    repo: Path
    db: sqlite3.Connection
    commit: str
    changed: dict[str, str]
    """The files that this checkout has otherwise than the commit, with their text. One that is gone has none."""
    gone: int
    others: dict[str, int]
    """Languages that nobody reads here, with the number of files."""
    large: list[str]
    """Program files that are too large to be one that a person writes."""


class Place(NamedTuple):
    repo: str
    """The name of its repository, if there are several."""
    path: str
    name: str
    a: int
    b: int
    doc: str
    uses: list[tuple[str, str, int]]
    used_by: list[tuple[str, str, int]]
    code: str


# ---- One map for each commit --------------------------------------------------------------------------------------------


def _folder(config: paths.HarnessPaths, git: Path) -> Path:
    """Where the maps of a repository lie, the same for all its worktrees."""
    name = hashlib.sha256(os.fsencode(git)).hexdigest()[:16]
    return config.cache / "where" / name


def _file(folder: Path, commit: str) -> Path:
    return folder / f"{commit}.{where_map.FORM}.db"


def _kept(folder: Path) -> list[Path]:
    """The maps that are there, the newest first."""
    found: list[tuple[float, Path]] = []
    for one in folder.glob(f"*.{where_map.FORM}.db"):
        with suppress(OSError):
            found.append((one.stat().st_mtime, one))
    return [one for _, one in sorted(found, reverse=True)]


def _own(repo: Path) -> str:
    """The commit that is checked out, or nothing if there is none yet."""
    ask = ("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    return calm_git.look(repo, *ask, missing=True).decode().strip()


def tip(repo: Path) -> str:
    """The commit of the main line that a map is made of: of the published lines the one that has moved last."""
    lines, _ = own_changes.published(repo, own_changes.lines_of(repo), ())
    ask = ("rev-list", "--no-walk=sorted", "--max-count=1", "--end-of-options")
    found = calm_git.look(repo, *ask, *lines).decode().strip() if lines else _own(repo)
    if not found:
        raise NoAnswer("where_no_commit")
    return found


def make(repo: str, folder: str, commit: str) -> None:
    """Make one map, in a process of its own. Whoever comes second goes at once."""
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


def _why(folder: Path, why: str) -> None:
    with suppress(HarnessError):
        files.atomic_write(folder / "why", why.encode())


def _make(repo: Path, folder: Path, commit: str) -> None:
    for old in folder.glob("*.tmp*"):
        # Whoever wrote it had the lock that we hold now, and is gone.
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
    keep = {_file(folder, commit), *_kept(folder)[:KEPT]}
    for old in folder.glob("*.db"):
        if old not in keep:
            old.unlink(missing_ok=True)
    _forget(folder, repo)


def _worn(at: Path) -> bool:
    """No map goes on from a damaged one either."""
    try:
        with closing(_reader(at)) as db:
            return where_map.worn(db)
    except sqlite3.Error:
        return True


def _forget(folder: Path, repo: Path) -> None:
    """The maps of repositories that are gone go too."""
    files.atomic_write(folder / "of", os.fsencode(parity.store(repo).resolve()))
    for one in folder.parent.iterdir():
        with suppress(OSError):
            if not os.path.isdir((one / "of").read_bytes()):
                shutil.rmtree(one)


def _begin(repo: Path, folder: Path, commit: str) -> subprocess.Popen[bytes] | None:
    """Have the map made, once, however many ask in the same second. Whoever has begun it gets the process."""
    mark = folder / "begun"
    if files.lock_is_held(folder / "lock"):
        return None
    with suppress(HarnessError), files.exclusive_lock(folder / "begin", timeout_s=1):
        with suppress(OSError):
            if 0 <= time.time() - mark.stat().st_mtime < _BEGUN_S:
                return None
        if files.lock_is_held(folder / "lock"):
            return None
        mark.touch(0o600)
        (folder / "why").unlink(missing_ok=True)
        return migration_view.away("from harness_core.where import make; make(*sys.argv[2:])", str(repo), str(folder), commit)  # fmt: skip
    return None


def _wait(repo: Path, folder: Path, commit: str, until: float) -> Path:
    """The map of this commit, as soon as it is there."""
    at = _file(folder, commit)
    mine: subprocess.Popen[bytes] | None = None
    while not at.exists():
        # Whoever was at it can have been ended, and then it's the next one's turn.
        mine = _begin(repo, folder, commit) or mine
        with suppress(OSError):
            raise NoAnswer("where_not_made", why=(folder / "why").read_text())
        if time.monotonic() > until:
            raise NoAnswer("where_being_made")
        time.sleep(0.1)
    if mine:
        # It only tidies up now.
        with suppress(subprocess.TimeoutExpired):
            mine.wait(5)
    return at


def _nearest(repo: Path) -> tuple[str, list[str]]:
    """The commit whose map fits this checkout, and the files that are otherwise here: the main line as it stands now, or if that is
    far away the commit where the checkout has left it, or else its own. If not, each question would read half the program."""
    line = tip(repo)
    commit, changed = line, _changed(repo, line)
    if len(changed) > FAR and (own := _own(repo)):
        left = calm_git.look(repo, "merge-base", own, line, missing=True)
        for one in (left.decode().strip(), own):
            # harness: allow-loop-io these two
            if len(changed) > FAR and one and len(some := _changed(repo, one)) < len(changed):  # fmt: skip
                commit, changed = one, some
    if len(changed) > TOO_MANY:
        raise NoAnswer("where_too_many_open", many=len(changed))
    return commit, changed


def _map(repo: Path, git: Path, wait_s: float) -> tuple[Path, str, list[str]]:
    """The map that fits this checkout (`_nearest`), its commit, and the files that are otherwise here. As long as that one is being
    made, another one that is near enough does as well."""
    until = time.monotonic() + wait_s
    folder = _folder(paths.resolve(), git)
    commit, changed = _nearest(repo)
    if not (at := _file(folder, commit)).exists():
        _ready(folder)
        for other in _kept(folder):
            one = other.name.partition(".")[0]
            # harness: allow-loop-io the two maps that are kept
            if len(some := _changed(repo, one)) <= FAR:
                _begin(repo, folder, commit)
                return other, one, some
        at = _wait(repo, folder, commit, until)
    # The two that were used last are kept.
    with suppress(OSError):
        os.utime(at)
    return at, commit, changed


def _ready(folder: Path) -> None:
    try:
        files.ensure_private_dir(folder, base=paths.resolve().cache)
    except HarnessError as exc:
        raise NoAnswer("where_not_made", why=exc.code) from None


# ---- What this checkout has otherwise -----------------------------------------------------------------------------------


def _changed(repo: Path, commit: str) -> list[str]:
    """Each program file that is another one here than in the commit, or is gone."""
    raw = calm_git.look(repo, "diff", "--name-only", "--no-renames", "-z", commit)
    raw += calm_git.look(repo, "ls-files", "--others", "--exclude-standard", "-z")
    names = {os.fsdecode(name) for name in raw.split(b"\0") if name}
    return sorted(filter(reach.is_code, names))


def _text(at: Path) -> str | None:
    """An ordinary file of a size that a person writes. A link is no file of this program."""
    try:
        with open(
            os.open(at, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        ) as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > reach.LARGEST:
                return None
            return file.read().decode(errors="replace")
    except OSError:
        return None


def _left(repo: Path, commit: str, changes: Iterable[str]) -> tuple[dict[str, int], list[str]]:  # fmt: skip
    """What nobody reads here: files in other languages, how many of each, and program files that are too large."""
    others: dict[str, int] = {}
    large = [path for path in changes if _size(repo / path) > reach.LARGEST]
    for row in calm_git.look(repo, "ls-tree", "-r", "-l", "-z", commit).split(b"\0"):
        said, _, name = row.partition(b"\t")
        path = os.fsdecode(name)
        if language := _OTHERS.get(path.rpartition(".")[2].lower()):
            others[language] = others.get(language, 0) + 1
        elif row and reach.is_code(path) and path not in changes:
            size = said.split()[-1]
            large += [path] if size.isdigit() and int(size) > reach.LARGEST else []
    return dict(sorted(others.items(), key=lambda row: (-row[1], row[0]))), large


def _size(at: Path) -> int:
    try:
        return at.lstat().st_size
    except OSError:
        return 0


def repositories(root: Path) -> list[tuple[Path, Path]]:
    """Those of the program that this folder belongs to, each with its Git folder."""
    found = own_changes.checkouts(root)
    if not found:
        raise NoAnswer("where_no_repository")
    if len(found) > ONE_PROJECT:
        raise NoAnswer("where_no_project", many=len(found))
    return found


@contextmanager
def asks_git(repo: Path) -> Generator[None]:
    """If one of them can't be read, the answer isn't about the others alone without a word."""
    try:
        yield
    except NoAnswer:
        raise
    except HarnessError as exc:
        raise NoAnswer("where_not_readable", repo=screen.name(repo.name), why=exc.code) from exc  # fmt: skip


@contextmanager
def opened(root: Path, wait_s: float = WAIT_S) -> Generator[list[Map]]:
    """The map of each repository that this folder lies in or holds, as whoever asks has it."""
    found: list[Map] = []
    try:
        for repo, git in repositories(root):
            # harness: allow-loop-io the few repositories of one project
            with asks_git(repo):
                found.append(_one(repo, git, wait_s))
        yield found
    finally:
        for one in found:
            one.db.close()


def _reader(at: Path) -> sqlite3.Connection:
    """A map never changes once it has its name, so nothing is locked, and whoever may write nothing can read it too."""
    return sqlite3.connect(f"{at.as_uri()}?mode=ro&immutable=1", uri=True)


def _one(repo: Path, git: Path, wait_s: float) -> Map:
    at, commit, changed = _map(repo, git, wait_s)
    try:
        db = _reader(at)
    except sqlite3.OperationalError:
        # It was the oldest one, and has gone in this very moment.
        at, commit, changed = _map(repo, git, wait_s)
        db = _reader(at)
    texts = {path: _text(repo / path) for path in changed}
    if changed:
        copy = sqlite3.connect(":memory:", isolation_level=None)
        with closing(db):
            db.backup(copy)
        db = copy
        where_map.replace(db, changed, ((path, "", text) for path, text in texts.items() if text is not None))  # fmt: skip
    there = {path: text for path, text in texts.items() if text is not None}
    return Map(repo, db, commit, there, len(texts) - len(there), *_left(repo, commit, texts.keys()))  # fmt: skip


@contextmanager
def of_the_line(root: Path, wait_s: float) -> Generator[list[Map]]:
    """The map of the main line as it stands now, for each repository, and nothing of what somebody has open."""
    found: list[Map] = []
    until = time.monotonic() + wait_s
    try:
        for repo, git in repositories(root):
            with asks_git(repo):
                folder, commit = _folder(paths.resolve(), git), tip(repo)
            _ready(folder)
            # harness: allow-loop-io the few repositories of one project
            found.append(Map(repo, _reader(_wait(repo, folder, commit, until)), commit, {}, 0, {}, []))  # fmt: skip
        yield found
    finally:
        for one in found:
            one.db.close()


# ---- The answer ---------------------------------------------------------------------------------------------------------


def _code(one: Map, wanted: Sequence[tuple[str, int, int]]) -> list[str]:
    """The lines of these places, without what is a secret."""
    blobs = dict(one.db.execute(f"SELECT path, blob FROM files WHERE path IN ({','.join('?' * len(wanted))})", [path for path, _, _ in wanted]))  # fmt: skip
    texts = dict(reach.texts(one.repo, [(path, blob) for path, blob in blobs.items() if blob]))  # fmt: skip
    texts |= {path: one.changed[path] for path in blobs.keys() & one.changed.keys()}
    said: list[str] = []
    for path, a, b in wanted:
        some = "\n".join(texts.get(path, "").split("\n")[a - 1 : b])
        some = credential_text.without(some, credential_text.in_code(some))
        said.append("".join(c for c in some if c.isprintable() or c in "\n\t"))
    return said


def _around(db: sqlite3.Connection, ids: Iterable[int], most: int) -> dict[tuple[int, str], list[tuple[str, str, int]]]:  # fmt: skip
    """What each of these places names (`uses`), and who names it (`used_by`), the most telling first. Only what is sure: a list
    with things in it that merely have the same name leads somebody to the wrong place. `CROSS JOIN` keeps SQLite to this order:
    left to itself it reads all that every place of the program names."""
    db.execute("CREATE TEMP TABLE IF NOT EXISTS shown(id INTEGER PRIMARY KEY)")
    db.execute("DELETE FROM shown")
    db.executemany("INSERT OR IGNORE INTO shown VALUES(?)", [(i,) for i in ids])
    found: dict[tuple[int, str], list[tuple[str, str, int]]] = {}
    for how, i, path, name, a in db.execute(
        "SELECT how, i, f.path, p.name, p.a FROM ("
        "SELECT 'uses' AS how, a.id AS i, b.id AS j, n.used AS much FROM shown s CROSS JOIN places a ON a.id = s.id CROSS JOIN uses u ON u.place = a.id"
        f" CROSS JOIN names n ON n.id = u.name AND n.defined > 0 CROSS JOIN places b ON b.last = n.id WHERE a.id <> b.id AND {where_map.SURE}"
        " UNION ALL SELECT 'used_by', b.id, a.id, (SELECT count(*) FROM uses o WHERE o.place = a.id) FROM shown s CROSS JOIN places b ON b.id = s.id"
        f" CROSS JOIN names n ON n.id = b.last CROSS JOIN uses u ON u.name = n.id CROSS JOIN places a ON a.id = u.place WHERE a.id <> b.id AND {where_map.SURE}"
        ") JOIN places p ON p.id = j JOIN files f ON f.id = p.file ORDER BY much, j"
    ):
        row = found.setdefault((i, how), [])
        if len(row) < most and (path, name, a) not in row:
            row.append((path, name, a))
    return found


def _places(maps: Sequence[Map], hits: Sequence[tuple[int, int]], code: int, near: int) -> list[Place]:  # fmt: skip
    """All about these places, in this order. The first `code` ones with their lines."""
    found: dict[tuple[int, int], Place] = {}
    first = set(hits[:code])
    for n, one in enumerate(maps):
        ids = [i for m, i in hits if m == n]
        if not ids:
            continue
        repo = one.repo.name if len(maps) > 1 else ""
        around = _around(one.db, ids, near)
        # harness: allow-loop-io the few repositories of one project
        rows = one.db.execute(f"SELECT p.id, f.path, p.name, p.a, p.b, p.doc FROM places p JOIN files f ON f.id = p.file WHERE p.id IN ({','.join('?' * len(ids))})", ids).fetchall()  # fmt: skip
        shown = [(path, a, b) for i, path, _, a, b, _ in rows if (n, i) in first]
        lines = dict(zip(shown, _code(one, shown), strict=True))
        for i, path, name, a, b, doc in rows:
            uses, used_by = (around.get((i, how), []) for how in ("uses", "used_by"))
            found[n, i] = Place(repo, path, name, a, b, doc, uses, used_by, lines.get((path, a, b), ""))  # fmt: skip
    return [found[hit] for hit in hits]


def look(maps: Sequence[Map], *wishes: str) -> tuple[list[Place], list[str]]:
    """The places that fit, and further files in which one could lie. Several texts are one wish in several wordings."""
    if not (wishes := tuple(filter(where_rank.words, wishes))):
        raise NoAnswer("where_no_words")
    # harness: allow-loop-io the few repositories of one project
    if not any(one.db.execute("SELECT 1 FROM places LIMIT 1").fetchone() for one in maps):  # fmt: skip
        raise NoAnswer("where_no_code", others=_unread(maps))
    hits = where_rank.together([one.db for one in maps], wishes, SHOWN + 200)
    if not hits:
        raise NoAnswer("where_nothing")
    here = {(hit.map, hit.file) for hit in hits[:SHOWN]}
    more = [at for at in dict.fromkeys((hit.map, hit.file) for hit in hits[SHOWN:]) if at not in here][:ALSO]  # fmt: skip
    # harness: allow-loop-io the few further files, `ALSO` at most
    also = [(maps[n].repo.name if len(maps) > 1 else "", maps[n].db.execute("SELECT path FROM files WHERE id = ?", (f,)).fetchone()[0]) for n, f in more]  # fmt: skip
    return _places(maps, [(hit.map, hit.place) for hit in hits[:SHOWN]], WHOLE, NEAR), ["/".join(filter(None, one)) for one in also]  # fmt: skip


def _unread(maps: Sequence[Map], share: float = 0.1) -> str:
    """The languages that nobody has read, if they are at least such a share of what was read."""
    # harness: allow-loop-io the few repositories of one project
    read = sum(one.db.execute("SELECT count(*) FROM files").fetchone()[0] for one in maps)  # fmt: skip
    left: dict[str, int] = {}
    for one in maps:
        for language, many in one.others.items():
            left[language] = left.get(language, 0) + many
    much = [f"{many:,} files in {name}" for name, many in left.items() if many > share * read]  # fmt: skip
    return f" Not read: {', '.join(much)}." if much else ""


def _mostly_unread(maps: Sequence[Map]) -> str:
    """Said first, so that nobody takes the answer for more than it is."""
    much = _unread(maps, 1).strip()
    return (
        f"Careful, most of this program is in other languages. {much} So the right place may not be among these.\n"
        if much
        else ""
    )


def _path(one: Place) -> str:
    return screen.name(f"{one.repo}/{one.path}" if one.repo else one.path)


def _short(path: str) -> str:
    """The end of a path, as far as one needs it to know which file is meant."""
    *_, folder, file = ("", *path.split("/"))
    return screen.name(f"{folder}/{file}" if file.partition(".")[0] in _EVERYWHERE and folder else file)  # fmt: skip


def _near(one: Place, most: int) -> str:
    said = ""
    for how, rows in (("used by", one.used_by), ("uses", one.uses)):
        if rows:
            # In its own file the name is enough.
            some = (f"{screen.name(name)} ({'' if path == one.path else _short(path)}:{a})" for path, name, a in rows[:most])  # fmt: skip
            said += f"\n    {how}: {', '.join(some)}"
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


def text(maps: Sequence[Map], found: Sequence[Place], also: Sequence[str], above: str = "") -> str:  # fmt: skip
    """The answer for whoever begins the work, in at most `MOST` letters. What belongs to one file stands together, and the
    numbers say which place is the likeliest. `above` is said first, with the commits in it."""
    first = f"{_mostly_unread(maps)}The places that fit best, 1 is the likeliest. `harness where --show FILE:NAME` shows one whole, with everything that uses it."
    if above:
        first = f"{above.format(' and '.join(_commits(maps)))}\n{first}"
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
    return "\n".join([first, *(line for path, some in rows.items() for line in (path, *some)), end])  # fmt: skip


def _commits(maps: Sequence[Map]) -> list[str]:
    said: list[str] = []
    for one in maps:
        of = f" of {screen.name(one.repo.name)}" if len(maps) > 1 else ""
        here = len(one.changed) + one.gone
        more = f", and the {here} files that are otherwise in this checkout" if here > 1 else ", and the one file that is otherwise in this checkout" if here else ""  # fmt: skip
        said.append(f"commit {one.commit[:9]}{of}{more}")
    return said


def _notes(maps: Sequence[Map], commits: bool) -> list[str]:
    said = [f"From {one}." for one in _commits(maps)] if commits else []
    if large := [path for one in maps for path in one.large]:
        said.append(f"Too large to be read: {screen.named(large)}.")
    return [*said, *filter(None, [_unread(maps).strip()])]


def data(maps: Sequence[Map], found: Sequence[Place], also: Sequence[str] = ()) -> dict[str, Any]:  # fmt: skip
    def row(one: Place) -> dict[str, Any]:
        near = {how: [{"path": path, "name": name, "line": a} for path, name, a in rows] for how, rows in (("uses", one.uses), ("used_by", one.used_by))}  # fmt: skip
        return {"repo": one.repo, "path": one.path, "name": one.name, "lines": [one.a, one.b], "says": one.doc, **near, "code": one.code}  # fmt: skip

    of = [{"repo": one.repo.name, "commit": one.commit, "changed_here": sorted(one.changed), "gone_here": one.gone, "not_read": one.others, "too_large": one.large} for one in maps]  # fmt: skip
    return {"maps": of, "places": [row(one) for one in found], "also": list(also)}


def show(maps: Sequence[Map], said: str) -> list[Place]:
    """The places of that name, whole: `FILE:NAME`, or `NAME` for the whole program. Three at most."""
    path, colon, name = said.rpartition(":")
    path = path.removeprefix("./") if colon else ""
    hits: list[tuple[int, int]] = []
    for n, one in enumerate(maps):
        at = path.removeprefix(f"{one.repo.name}/") if len(maps) > 1 else path
        # harness: allow-loop-io the few repositories of one project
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
        rest = f"\n… {more} more lines, from line {one.a + SHOW_LINES} on" if more > 0 else ""  # fmt: skip
        said.append(f"{_path(one)}:{one.a}-{one.b} {screen.name(one.name)}{_near(one, 60)}\n" + "\n".join(lines[:SHOW_LINES]) + rest)  # fmt: skip
    return "\n\n".join(said)


def parts(root: Path) -> dict[str, Any]:
    """The program that this folder belongs to, for a picture (`where_picture`)."""
    from harness_core import where_picture

    return where_picture.parts(root)


def working(root: Path) -> list[dict[str, Any]]:
    """Who is at work here now, and in which of these parts."""
    from harness_core import where_picture

    return where_picture.working(root)


def places(root: Path, wishes: Sequence[str], above: str, wait_s: float = 5.0) -> str:
    """The answer beside an order that a program has read. No answer is an empty text, whatever the reason: nobody's order waits for
    this, or fails because of it. If there is no map yet, one is there the next time. If most of the program is in languages that
    nobody reads here, it says nothing, because nobody has asked for it."""
    try:
        with opened(root, wait_s) as maps:
            if _mostly_unread(maps):
                return ""
            return text(maps, *look(maps, *wishes), above)
    except (HarnessError, OSError, sqlite3.Error, ValueError, LookupError, RecursionError, MemoryError):  # fmt: skip
        return ""
