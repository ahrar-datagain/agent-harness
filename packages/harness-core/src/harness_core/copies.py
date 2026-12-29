"""The copy of this machine's unfinished work, as text that anyone can open.

It has every file version once and whole, by Git's number of it (`files/`), and for each piece of work a text to read and a
table that says which file goes where (`pieces/`). What several branches share and the server lacks stands in `lines/`, old
states in `old/`. `LIST.txt` says what there is and how much is missing, and `MISSING.txt` names all of that.

**Every content goes through one gate** (`_Store.look`): its name is asked, then its size, then what is in it. What changed is
compared only from texts that passed there. **Every word of somebody** (names of branches, folders and files, titles, messages)
goes through one rule (`copies_text.safe`), and the state as a whole once more before it is written.

**What holds, wherever a run ends:**

1. Each file version of unfinished work is in the copy, or it is named there with the reason why not.
2. Nothing that the rule for secrets finds is in the copy, in no part of it. With another rule everything is looked at anew
   before anything else happens, also what is gone from this machine, what was cut before, and what the last run wrote down.
3. Nothing changes in a repository, not even its object store.
4. The list is written last. A run that was cut off leaves the old one, and all that it names is still there.

Only the folder of the copy is written to, and nothing of it goes away here but what a new rule no longer allows."""

import ctypes
import hashlib
import json
import os
import platform
import re
import shutil
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    copies_allowed,
    copies_compare,
    copies_pieces,
    copies_text,
    credential_text,
    files,
    hidden_files,
    machines,
    migration_map,
    open_file,
    own_changes,
    parity,
    paths,
    threads,
    workspace_policy,
)
from harness_core.copies_allowed import (
    CUT,
    MAY,
    PART,
    RULE,
    SECTION,
    WHOLE,
    Settings,
)
from harness_core.copies_pieces import (
    BRANCH,
    CHANGED,
    FOLDER,
    GONE,
    NEW,
    OLD,
    STAGED,
    UNDER,
    Checkout,
    Open,
    Pair,
    Piece,
    Work,
)
from harness_core.copies_text import COMMITTED, IN, KEPT, OPEN, OUT, PATCH, File
from harness_core.errors import HarnessError
from harness_core.leak.git import object_batch
from harness_core.leak.repository import within

type Row = dict[str, Any]

FORM: Final = 1
FREE_GB: Final = 20
"""With less room on the disk nothing more is copied."""

ALL: Final = "all"
_STATE: Final = "state.json"
_LOCK: Final = ".lock"
_OURS: Final = re.compile(
    r"files|pieces|lines|old|lists|\.now|\.new|\.old|\.lock(\.turn)?"
    r"|(\.)?(state\.json|LIST\.txt|MISSING\.txt)(?(2)\.\w+\.tmp)"
)
"""What we ourselves put into the folder of a copy."""
_HALF: Final = re.compile(r"\..+\.\w+\.tmp")
"""What `files.atomic_write` calls a file until it is whole."""
_ERRORS: Final = HarnessError, OSError, ValueError


def folder(config: paths.HarnessPaths) -> Path:
    """Where the copy of this machine lies if nobody says something else. The number is that of its form."""
    return (
        config.state / f"copies-{FORM}" / (copies_text.slug(platform.node()) or "here")
    )


def look(config: paths.HarnessPaths, to: Path | None = None) -> tuple[Path, Row]:
    """How the copy stands, for somebody who only reads. Empty if there is none."""
    root = to.absolute() if to else folder(config)
    return root, state_of(root) if root.is_dir() else {}


def _root(config: paths.HarnessPaths, to: Path | None) -> Path:
    """The folder of the copy, readable only for its owner. A repository would take what is in it along to others. Of a link on
    the way to it counts where it leads."""
    root = Path(os.path.abspath(to)) if to else folder(config)
    if in_repository(root.resolve()):
        raise HarnessError("copies_folder_in_repository", paths=[root])
    inside = {at.name: at for at in root.iterdir()} if root.is_dir() else {}
    # Whoever begins takes the lock first. A folder with a lock and no state is one whose first run was cut off just then.
    begun = _LOCK in inside or f"{_LOCK}.turn" in inside
    if inside and _STATE not in inside:
        if not begun or not all(map(_OURS.fullmatch, inside)):
            raise HarnessError("copies_folder_not_empty", paths=[root])
    for name, at in inside.items():
        if _OURS.fullmatch(name) and (link := _link_in(at)):
            raise HarnessError("copies_folder_has_link", paths=[link])
    return files.ensure_private_dir(root, base=None if to else config.state)


def _link_in(at: Path) -> Path | None:
    """The first link in one of our own folders. We make none, and whoever followed one would read or write somewhere else."""
    if at.is_symlink():
        return at
    for on, folders, names in os.walk(at):
        for name in (*folders, *names):
            if os.path.islink(link := os.path.join(on, name)):
                return Path(link)
    return None


def in_repository(real: Path) -> bool:
    """Whether a folder without links on the way to it lies in a repository, also in one that has no checkout."""

    def bare(at: Path) -> bool:
        return (at / "HEAD").is_file() and all(
            (at / one).is_dir() for one in ("objects", "refs")
        )

    return any(os.path.lexists(at / ".git") or bare(at) for at in (real, *real.parents))


def state_of(root: Path) -> Row:
    """What the last run wrote down. Empty if there was none."""
    found = cast(Row, files.read_state(root / _STATE))
    if found and found.get("form") != FORM:
        raise HarnessError("copies_form_changed", paths=[root])
    return found


# --- the store of file versions --------------------------------------------------------------------------------------------


class _Look(NamedTuple):
    state: str
    why: str
    size: int
    rest: str = ""
    """The number of what is left if something was cut out."""
    text: bytes = b""
    """What may be shown of it. Only for one that is not kept, because the others lie in the copy."""


type Read = Callable[[str, int], bytes | int | None]
"""The content of a version, or only its size if that is more than somebody wants to have, or nothing if Git has lost it."""


class _Store:
    """Each file version once. What was found in one is remembered by its number, as long as the rule is the same."""

    def __init__(self, root: Path, seen: dict[str, list[Any]]) -> None:
        self.root, self.seen = root, seen
        self.took: dict[tuple[str, str], tuple[str, str]] = {}
        self.have: set[str] = set()
        self.pending: set[str] | None = None
        self.wrote = 0
        # Whoever left something half done was cut off, and only one at a time writes here.
        copies_compare.clear(root)
        for at, _, names in os.walk(root):
            for name in filter(_HALF.fullmatch, names):
                (Path(at) / name).unlink()
        for _, _, names in os.walk(root / "files"):
            self.have.update(name for name in names if not _HALF.fullmatch(name))

    def _at(self, name: str) -> Path:
        return self.root / "files" / name[:2] / name

    def _read(self, name: str) -> bytes:
        data = files.read_bytes(self._at(name))
        if data is None:
            raise FileNotFoundError(name)
        return data

    def _write(self, name: str, data: bytes) -> None:
        # Older copies can have a cut text but no recorded digest of what was left.
        # Never replace bytes referenced by any table, even while considering a new one.
        if name in self.have:
            if self._read(name) != data:
                raise HarnessError("copies_version_changed")
            return
        at = self._at(name)
        files.ensure_private_dir(at.parent, base=self.root)
        files.atomic_write(at, data, durable=False)
        self.have.add(name)
        self.wrote += len(data)

    def put(self, name: str, data: bytes) -> None:
        """A text or a table. One that is the same as before is not written."""
        at = self.root / name
        files.ensure_private_dir(at.parent, base=self.root)
        current = (
            self.root / _NEW / name if self.pending and name in self.pending else at
        )
        if files.read_bytes(current) != data:
            if self.pending is not None:
                self.pending.add(name)
                at = self.root / _NEW / name
                files.ensure_private_dir(at.parent, base=self.root)
            files.atomic_write(at, data, durable=False)
            self.wrote += len(data)

    def look(
        self,
        path: str,
        mode: str,
        oid: str,
        limit: float,
        read: Read,
        *,
        meant: bool = False,
        known: bool = False,
        keep: bool = True,
    ) -> _Look:
        """The gate. Nothing of a file is written or shown that did not come through here. First its name is asked, then its
        size, before anything is read, and then what is in it.

        With `keep` it lies in the copy afterwards, and without it the answer has the text. `meant` and `known` are
        those of `why_not`."""
        if why := copies_allowed.why_not(path, mode, meant, known):
            return _Look(OUT, why, 0)
        how = copies_allowed.way(path)
        mark = f"{oid}.{how}"
        said, size, *more = self.seen.get(mark, [None, 0])
        # What an earlier version of the harness cut has no number yet.
        rest = more[0] if more else ""
        if why := copies_allowed.too_large(size, limit):
            return _Look(OUT, why, size)
        name, text = self._named(oid, said), b""
        there = name in self.have and (name != oid + CUTS or bool(rest))
        if said is not None and there and not keep:
            text = self._read(name)
        elif said is None or name and not there:
            data = read(oid, int(limit * 1_000_000))
            if data is None:
                return _Look(OUT, "Git has lost it", 0)
            if isinstance(data, int):
                self.seen[mark] = [None, data]
                return _Look(OUT, copies_allowed.too_large(data, limit), data)
            size = len(data)
            text, said = copies_allowed.content(data, how)
            rest = self._rest(oid, text, said)
            name = self._named(oid, said)
            if keep and name:
                self._write(name, text)
            self.seen[mark] = [said, size, *[rest] * bool(rest)]
        if not name:
            return _Look(OUT, said, size)
        if said.startswith(CUT):
            return _Look(copies_text.CUT, said.removeprefix(CUT), size, rest, text)
        return _Look(IN, said, size, "", text)

    @staticmethod
    def _named(oid: str, said: str | None) -> str:
        """Under which name a version lies in the copy, going by what was said of it. Empty if it must not lie there."""
        if said is None:
            return ""
        return oid + CUTS if said.startswith(CUT) else f"{oid}.txt" * (said in WHOLE)

    @staticmethod
    def _rest(oid: str, clean: bytes, said: str) -> str:
        """The number of a text that something was cut out of. With it one can see later whether it is still the same."""
        long = len(oid) == 64
        return copies_pieces.number(clean, long) if said.startswith(CUT) else ""

    def text(self, one: File) -> bytes:
        """A version as it is in the copy."""
        end = CUTS if one.state == copies_text.CUT else ".txt"
        return self._read(one.oid + end)

    def take(self, was: Path, one: File) -> File:
        """A row of a table that an earlier rule has made, in a copy that lies in the folder `was`. The version comes along if
        the rule of today lets it in: by its name, its kind and its content, and also if something was cut out before."""
        if one.how == GONE and one.state != OUT:
            return _gone(one.where, one.path)
        clean = one._replace(path=copies_allowed.safe(one.path))
        if one.state not in _THERE:
            return clean
        if why := _why_not(one):
            return clean._replace(state=OUT, why=why, rest="")
        key = one.oid, copies_allowed.way(one.path)
        if key not in self.took:
            self.took[key] = self._take(was, *key)
        why, rest = self.took[key]
        if why in WHOLE:
            return clean._replace(state=IN, why=why, rest="")
        if not why.startswith(CUT):
            return clean._replace(state=OUT, why=why, rest="")
        kinds = {*why.removeprefix(CUT).split(", ")}
        kinds |= {*one.why.split(", ")} if one.state == copies_text.CUT else set()
        may = [MAY] if MAY in why else []
        why = ", ".join([*sorted(kinds - {"", MAY}), *may])
        return clean._replace(state=copies_text.CUT, why=why, rest=rest)

    def _take(self, was: Path, oid: str, how: str) -> tuple[str, str]:
        """What the rule of today says of a version, and the number of what is left if something is cut out of it."""
        for end in (".txt", CUTS):
            at = was / "files" / oid[:2] / f"{oid}{end}"
            if (data := files.read_bytes(at)) is not None:
                break
        else:
            return _AWAY, ""
        clean, why = copies_allowed.content(data, how)
        if end == CUTS and why in WHOLE:
            why = CUT + why
        rest = self._rest(oid, clean, why)
        if end != CUTS:
            self.seen[f"{oid}.{how}"] = [why, len(data), *[rest] * bool(rest)]
        name = self._named(oid, why)
        if name and name not in self.have:
            if clean != data or not self._link(name, at):
                self._write(name, clean)
        return why, rest

    def _link(self, name: str, at: Path) -> bool:
        """Let the same file lie here too, so that it needs no more room. Not every disk can do that."""
        files.ensure_private_dir(self._at(name).parent, base=self.root)
        try:
            os.link(at, self._at(name), follow_symlinks=False)
        except OSError:
            return False
        self.have.add(name)
        return True


_AWAY: Final = "it is no longer in the copy"
CUTS: Final = "-cut.txt"
_THERE: Final = (IN, copies_text.CUT)
_MEANT: Final = (COMMITTED, UNDER)
"""Files of commits. Whoever commits a file means it for others."""


def _why_not(one: File) -> str:
    return copies_allowed.why_not(
        one.path, one.mode, one.where in _MEANT, one.how != NEW
    )


def _clean(one: Any) -> Any:
    """Whatever was written down of names and words, with the rule for secrets."""
    if isinstance(one, str):
        return copies_allowed.safe(one)
    if isinstance(one, dict):
        its = cast(dict[str, Any], one)
        return {copies_allowed.safe(key): _clean(each) for key, each in its.items()}
    if isinstance(one, list | tuple):
        return [_clean(each) for each in cast(Sequence[Any], one)]
    return one


# --- a new rule ---------------------------------------------------------------------------------------------------------

_NEW: Final = ".new"
_OLD: Final = ".old"
_FOLDERS: Final = ("files", "pieces", "lines", "old", "lists")
_DAY: Final = re.compile(r"\d{4}-\d\d-\d\d\.txt")


def _renewed(root: Path, before: Row) -> Row:
    """Make the copy anew with the rule of today, and give back its state.

    It is made in a folder of its own, out of what the state names, and everything goes through the gate. What no state names
    stays behind: a run that was cut off has left it. The new copy counts as soon as its state is on the disk, which is the
    last of it. So wherever this ends there is one whole copy, and nobody has to know all places where an old word can be."""
    try:
        state = _made_anew(root, before)
    except Exception:
        # Such as a full disk. The one before is whole, and what was begun would only take room.
        with suppress(OSError):
            _away(root / _NEW)
        raise
    _put_in_place(root)
    return state


def _made_anew(root: Path, before: Row) -> Row:
    for part in _FOLDERS:
        files.ensure_private_dir(root / _NEW / part, base=root)
    store = _Store(root / _NEW, {})
    repos: dict[str, Row] = {}
    for name, was in before["repos"].items():
        name = _again(name)
        repos[name] = _taken_over(store, root, name, was)
    days = (
        f"lists/{at.name}" for at in root.glob("lists/*") if _DAY.fullmatch(at.name)
    )
    for name in (copies_text.LIST, copies_text.MISSING, *days):
        if said := files.read_bytes(root / name):
            text = copies_allowed.safe(said.decode(errors="surrogateescape"))
            store.put(name, _bytes(text))
    state: Row = _clean({**before, "repos": {}, "seen": {}})
    state |= {"rule": RULE, "repos": repos, "seen": store.seen}
    _on_disk(root)
    _keep(root / _NEW, state)
    return state


def _put_in_place(root: Path) -> None:
    """Let a copy that was made anew take the place of the one before. If it is not whole, it goes away. To delete the one before
    takes longest, so that comes last: until then nobody finds a part of the copy missing."""
    new, old = root / _NEW, root / _OLD
    if (new / _STATE).is_file():
        files.ensure_private_dir(old, base=root)
        # The state is the last. Until then the next run goes on here.
        for name in (*_FOLDERS, copies_text.LIST, copies_text.MISSING, _STATE):
            if (new / name).exists():
                if (root / name).is_dir():
                    (root / name).replace(old / name)
                (new / name).replace(root / name)
        _on_disk(root)
    _away(new)
    _away(old)


def _away(folder_: Path) -> None:
    if folder_.is_dir():
        shutil.rmtree(folder_)


def _taken_over(store: _Store, root: Path, name: str, was: Row) -> Row:
    """What the last run wrote down of a repository, with the rule of today, and its tables and texts. Our own files are called
    after branches and folders, so they may get another name too."""
    clean: Row = _clean(was)
    place = _place(name)
    for part in ("pieces", "gone", "lines", "below", "old"):
        rows: dict[str, Row] = {}
        for key, its in was.get(part, {}).items():
            one: Row = _clean(its)
            if "project" in one:
                one["project"] = name
            # What a folder is called has a number behind it if something was taken out.
            for its_name in ("folder", *["name"] * (its.get("kind") == FOLDER)):
                if path := its.get(its_name):
                    path = _again(copies_text.unquoted(path))
                    one[its_name] = copies_text.quoted(path)
            kind, _, last = its["text"].partition("/")
            last = last.rpartition("/")[2]
            if one.get("name") != its.get("name"):
                last = f"{copies_text.slug(one['name'])}-{its['text'][-8:]}"
            one["text"] = text = f"{kind}/{place}/{last}"
            rows[text if key == its["text"] else key] = one
            lacks = {said: n for said, n in one["lacks"].items() if "*" not in said}
            said = NO_TABLE
            if raw := files.read_bytes(root / f"{its['text']}.files"):
                table = copies_text.with_rows(raw, partial(store.take, root))
                store.put(f"{text}.files", table)
                these = copies_text.tables(table)
                lacks |= copies_text.lacks(copies_text.reasons(copies_text.rows(table)))
                said = "" if copies_text.whole(these) else copies_text.CUT_OFF
            one["lacks"] = lacks
            if raw := files.read_bytes(root / f"{its['text']}.txt"):
                # The lists look at the table itself each time. The text stays as it is written now.
                lacks = {said: 1} | lacks if said else lacks
                store.put(f"{text}.txt", _text_again(raw, part, lacks))
        clean[part] = rows
    return clean


def _text_again(raw: bytes, part: str, lacks: copies_text.Lacks) -> bytes:
    """A text without the lines of files, and without what the rule of today finds in the rest. A piece of today gets a new
    one in the same run. The earlier ones still have their tables and files."""
    before, found, _ = raw.decode(errors="surrogateescape").partition(PATCH)
    text = copies_allowed.safe(before)
    if part in ("pieces", "gone"):
        below = f"\n{copies_text.BELOW}\n" in text
        said = copies_text.verdict(lacks, below)
        text = said + text[text.find("\n") :]
    if found:
        text += f"{PATCH}\nThe rule for secrets has changed since. The table says what of its files is in the copy.\n"
    return _bytes(text)


NO_TABLE: Final = "its table is no longer in the copy, so nobody can say what it has"


def _place(name: str) -> str:
    """The folder of a repository in the copy."""
    return name.removeprefix("~/").strip("/") or "home"


# --- one repository -------------------------------------------------------------------------------------------------------

LOST: Final = "Git lacks a part of it, so its files could not be read"


def _bytes(text: str) -> bytes:
    return text.encode(errors="surrogateescape")


def _sign(*parts: bytes) -> str:
    return hashlib.sha256(b"\0".join(parts)).hexdigest()


def _how(row: copies_pieces.Row) -> str:
    return GONE if not row.oid else CHANGED if row.before else NEW


class _Change(NamedTuple):
    """A file whose lines a text shows, with what stood there before."""

    file: File
    path: str
    was: str
    before: str


class _Job(NamedTuple):
    """A text that has to be written, because something in it is another one than last time."""

    text: str
    said: str
    changes: list[_Change]


def _warn(store: _Store, one: Row, reason: str, *, earlier: float | None = None) -> Row:
    """Keep every row, including old table formats. Even earlier recovery readers see the warning."""
    warning = reason
    if earlier is not None:
        when = one.get("retained", earlier)
        date_ = f" from {copies_text.moment(when).strip()}" if when else ""
        warning = f"Earlier copy{date_} retained. {reason}"
        one = one | {"retained": when}
    previous = one.get("warning")
    lacks = {why: n for why, n in one["lacks"].items() if why != previous}
    lacks[warning] = 1
    text = one["text"]

    def read(suffix: str) -> bytes | None:
        name = text + suffix
        root = (
            store.root / _NEW if store.pending and name in store.pending else store.root
        )
        return files.read_bytes(root / name)

    if raw := read(".files"):
        top, gap, rows = raw.partition(b"\n\n")
        if gap:
            header = dict(line.split(b"\t", 1) for line in top.split(b"\n"))
            old = header.get(b"lacks", b"").split(b"; ")
            reasons = [why for why in old if why and why != _bytes(previous or "")]
            header[b"lacks"] = b"; ".join([*reasons, _bytes(warning)])
            top = b"\n".join(k + b"\t" + v for k, v in header.items())
            store.put(f"{text}.files", top + gap + rows)
    if raw := read(".txt"):
        head = copies_text.verdict(lacks, False)
        store.put(f"{text}.txt", _bytes(head + "\n") + raw.partition(b"\n")[2])
    return one | {"warning": warning, "lacks": lacks, "sign": ""}


class _Repo:
    """One repository on its way into the copy."""

    def __init__(
        self,
        store: _Store,
        name: str,
        work: Work,
        settings: Settings,
        titles: Mapping[str, str],
        before: Row,
    ) -> None:
        self.store, self.name, self.work = store, name, work
        self.settings, self.titles, self.before = settings, titles, before
        self.place = _place(name)
        self.about = {"form": str(FORM), "repository": copies_text.quoted(name)}
        self.lines: Row = {}
        self.below: dict[str, dict[str, File]] = {}
        self.pieces: Row = {}
        self.weeks: dict[str, list[tuple[Piece, list[File]]]] = defaultdict(list)
        self.jobs: list[_Job] = []
        self.checkouts: dict[str, Checkout] = {}
        self.coverage = ""

    def run(self) -> Row:
        repo, work = self.work.repo, self.work
        with object_batch(repo) as batch:

            def blob(oid: str, most: int) -> bytes | int | None:
                found = batch.request(oid)
                if found and found[1] > most:
                    batch.body(found[1])[1](0)
                    return found[1]
                return batch.whole(found[1]) if found else None

            self.blob = blob
            lines = {
                pair: None if rows is None else self._files(rows)
                for pair, rows in copies_pieces.changes(
                    repo, (one.pair for one in work.shared.values())
                )
            }
            for line, one in work.shared.items():
                its = lines[one.pair]
                self._line(line, its or [], its is None)
            pieces: dict[Pair, list[Piece]] = defaultdict(list)
            for piece in work.pieces:
                pieces[piece.pair].append(piece)
            for piece in pieces.pop(("", ""), []):
                self._piece(piece, [])
            for pair, rows in copies_pieces.changes(repo, pieces):
                for piece in pieces[pair]:
                    self._piece(piece, rows)
            old: Row = self.before.get("old", {})
            old = {week: self._week(week) for week in sorted({*self.weeks, *old})}
            self._write()
        return {
            "pieces": self.pieces,
            "lines": self.lines,
            "old": old,
        }

    def publish(self) -> Row | None:
        """Only immutable file versions can go straight into the copy. Until the final check,
        a changed shared table could invalidate even an untouched piece from the previous run."""
        pending = self.store.pending = set[str]()
        try:
            found = self.run()
            self.coverage = copies_pieces.recheck(self.work)
            previous = self.before.get("gone", {}) | self.before.get("pieces", {})
            held: dict[str, str] = {}
            for text, checkout in self.checkouts.items():
                if not checkout.trouble or checkout.trouble == copies_pieces.PRIVATE:
                    continue
                if text in previous and (
                    previous[text].get("open") or not self.pieces[text]["open"]
                ):
                    held[text] = checkout.trouble
                    pending.difference_update((f"{text}.txt", f"{text}.files"))
                elif checkout.trouble not in self.pieces[text]["lacks"]:
                    self.pieces[text] = _warn(
                        self.store, self.pieces[text], checkout.trouble
                    )
            # A shared commit can now be relative to a different server or common line.
            # Do not replace any of its dependencies when the earlier piece still needs them.
            conflict = any(previous[key]["line"] for key in held) and any(
                name.startswith("lines/")
                and name.endswith(".files")
                and (self.store.root / name).exists()
                for name in pending
            )
            self.store.pending = None
            if conflict:
                self.coverage = "The common line changed during an incomplete scan. Keep the originals and try again"
                for key, one in self.before["pieces"].items():
                    self.before["pieces"][key] = _warn(
                        self.store,
                        one,
                        held.get(key, self.coverage),
                        earlier=self.before["at"],
                    )
                return None
            for text, why in held.items():
                self.pieces[text] = _warn(
                    self.store, previous[text], why, earlier=self.before["at"]
                )
            for name in sorted(pending):
                (self.store.root / _NEW / name).replace(self.store.root / name)
            return found
        finally:
            self.store.pending = None
            _away(self.store.root / _NEW)

    def _file(self, where: str, row: copies_pieces.Row) -> tuple[File, int]:
        if PART in (row.mode, row.was) and copies_pieces.private_part(row.path):
            # A committed change can name the same excluded repository even without a checkout.
            return File(where, _how(row), "", "", OUT, copies_pieces.PRIVATE, ""), 0
        if not row.oid:
            return _gone(where, row.path), 0
        size = self.settings.file_mb
        meant = where in _MEANT
        look = self.store.look(
            *(row.path, row.mode, row.oid, size, self.blob),
            meant=meant,
            known=bool(row.before),
        )
        found = File(
            where,
            _how(row),
            row.mode,
            row.oid,
            look.state,
            look.why,
            copies_allowed.safe(row.path),
            look.rest,
        )
        return found, look.size

    def _line(self, line: str, found: list[File], lost: bool) -> None:
        """A commit of the common line. All that stand on it need its files, so there is no limit for all of them together."""
        one = self.work.shared[line]
        left = copies_text.missing(found) + [LOST] * lost
        text = f"lines/{self.place}/{line[:12]}"
        may = copies_text.doubtful(found)
        moved = line in self.work.stale
        said = copies_text.common(
            self.name, line, one.stands, one.base, left, may, moved
        )
        said += copies_text.commits(self.work.commits, one.own)
        said += copies_text.names(found)
        about = self.about | {"commit": line, "tree": one.pair[1], "base": one.base}
        about["line"] = one.stands if one.stands in self.work.shared else ""
        about["lacks"] = LOST if lost else ""
        self.store.put(f"{text}.txt", _bytes(said))
        self.store.put(f"{text}.files", copies_text.table(about, found))
        self.lines[line] = {"text": text, "lacks": self._lacks(found, *[LOST] * lost)}
        # What a file was further below doesn't count any more.
        below = dict(self.below.get(one.stands, {}))
        for file in found:
            below.pop(file.path, None)
            if file.state in (copies_text.CUT, OUT):
                below[file.path] = file
        self.below[line] = below

    def _lacks(self, found: Iterable[File], *more: str) -> copies_text.Lacks:
        return copies_text.lacks(
            copies_text.reasons(found) | {(said, "") for said in more}
        )

    def _files(self, rows: Iterable[copies_pieces.Row]) -> list[File]:
        return [self._file(COMMITTED, row)[0] for row in rows]

    def _within(
        self, rows: Iterable[tuple[str, copies_pieces.Row]], has: int
    ) -> tuple[list[File], int]:
        """The files of a piece, for as long as there is room for them. `has` is how much it has already, and afterwards."""
        found: list[File] = []
        for where, row in rows:
            one, size = self._file(where, row)
            if one.state != OUT and has + size > self.settings.piece_mb * 1_000_000:
                one = one._replace(state=OUT, why=self._full(size))
            has += size if one.state != OUT else 0
            found.append(one)
        return found, has

    def _full(self, size: int) -> str:
        most = f"{self.settings.piece_mb:g} MB of one piece"
        return f"{size / 1_000_000:.1f} MB, more than the {most} {copies_allowed.FULL}"

    def _piece(self, piece: Piece, rows: list[copies_pieces.Row] | None) -> None:
        main = COMMITTED if piece.kind in (BRANCH, FOLDER) else KEPT
        kept = [*((main, row) for row in rows or ()), *piece.aside]
        if piece.kind == OLD:
            year, week, _ = date.fromtimestamp(piece.when).isocalendar()
            found, _ = self._within(kept, 0)
            if rows is None:
                found.append(File(KEPT, CHANGED, "", "", OUT, LOST, "."))
            self.weeks[f"{year}-{week:02}"].append((piece, found))
            return
        # What is in no commit goes first: nobody else has it.
        loose, changes, has, last = self._open(piece.checkout)
        rest = self._within(kept, has)[0]
        changes += [
            _Change(one, row.path, row.was, row.before)
            for (where, row), one in zip(kept, rest, strict=True)
            if where == main and one.path
        ]
        found = [*loose, *rest]
        plain = [LOST] if rows is None else []
        plain += [f"{copies_text.WHERE[one].lower()}: {LOST}" for one in piece.lost]
        if piece.checkout and piece.checkout.trouble:
            plain.append(piece.checkout.trouble)
        row = self._row(piece, last)
        row["lacks"] = self._lacks(found, *plain)
        own = {one.path for one in found if one.where in (main, OPEN)}
        below = self.below.get(row["line"], {}).items()
        tip = self.work.commits.get(piece.tip)
        about = self.about | {
            "kind": piece.kind,
            "name": row["name"],
            "commit": piece.tip,
            "tree": tip.tree if tip else "",
            "base": piece.base,
            "line": row["line"],
            # For whoever brings it back: what it lacks that is no file.
            "lacks": "; ".join(plain),
            "busy": row["busy"],
        }
        missing = copies_text.missing(found, f"{row['text']}.files")
        said = copies_text.head(
            row,
            list(dict.fromkeys(plain + missing)),
            copies_text.missing(one for path, one in below if path not in own),
            copies_text.doubtful(found),
        )
        said += copies_text.commits(self.work.commits, piece.own)
        said += copies_text.names(found)
        # Older readers also need a warning. They know the table header, but not what "not compared"
        # means on a row whose readable contents are present.
        if any(copies_text.unchecked(one) for one in loose):
            about["lacks"] = "; ".join([*plain, copies_text.UNCERTAIN])
        table = copies_text.table(about, found)
        row["sign"] = _sign(RULE.encode(), _bytes(said), table)
        text = row["text"]
        self.pieces[text] = row
        if piece.checkout:
            self.checkouts[text] = piece.checkout
        self.store.put(f"{text}.files", table)
        if self.before.get("pieces", {}).get(text, {}).get("sign") == row["sign"]:
            if (self.store.root / f"{text}.txt").is_file():
                return
        self.jobs.append(_Job(text, said, changes))

    def _row(self, piece: Piece, last: float) -> Row:
        """What the list says of a piece."""
        at = piece.checkout
        line = piece.stands if piece.stands in self.lines else ""
        said = self.work.commits[piece.own[0]].said if piece.own else ""
        mark = _sign(piece.kind.encode(), _bytes(piece.name))[:8]
        name = copies_text.quoted(
            shown(Path(piece.name))
            if piece.kind == FOLDER
            else copies_allowed.safe(piece.name)
        )
        return {
            "kind": piece.kind,
            "name": name,
            "project": self.name,
            "tip": piece.tip,
            "base": piece.base,
            "line": line,
            "when": max(piece.when, last),
            "commits": len(piece.own),
            "open": len(at.files) if at else 0,
            "subject": copies_text.line(said.partition("\n")[0]),
            "thread": copies_text.line(self.titles.get(str(at.root), "")) if at else "",
            "folder": copies_text.quoted(shown(at.at)) if at else "",
            "busy": at.busy if at else "",
            "text": f"pieces/{self.place}/{copies_text.slug(name)}-{mark}",
        }

    def _week(self, week: str) -> Row:
        """The old states of a week. One that is not there any more stays with the others, as everything that is gone does."""
        text = f"old/{self.place}/{week}"
        states = [
            copies_text.Table(self._about_old(piece), found)
            for piece, found in self.weeks.get(week, ())
        ]
        now = {one.about["commit"] for one in states}
        was: Row = self.before.get("old", {}).get(week, {})
        raw = files.read_bytes(self.store.root / f"{text}.files")
        found = copies_text.tables(raw or b"")
        # Of a table that has lost its end the last one can be without a commit. Then it says nothing at all.
        named = {one.about["commit"]: one for one in found if one.about.get("commit")}
        before = [one for commit, one in named.items() if commit not in now]
        states += before
        states.sort(key=lambda one: (-int(one.about.get("when", 0)), one.about["name"]))
        # The list knows them too, so nobody takes a table that has lost some for a whole one.
        has = [one.about["commit"][:12] for one in states]
        lost = [one for one in was.get("commits", []) if one not in {*has}]
        cut = bool(was.get("cut"))
        if raw is not None and not copies_text.whole(found):
            # If the list does not know what was there, or a state without a name is neither one that is here now nor one that
            # the list misses, something else is lost. From then on the list remembers that.
            nameless = len(named) < len(found) and now <= {*named} and not lost
            cut |= "commits" not in was or nameless
        if not states:
            # Somebody took its table away. The list says so.
            return self.before["old"][week]
        earlier = {one.about["commit"] for one in before}
        said = copies_text.states(self.name, week, states, earlier)
        self.store.put(f"{text}.txt", _bytes(said))
        self.store.put(
            f"{text}.files", b"\n".join(copies_text.table(*one) for one in states)
        )
        plain = [copies_text.lost(lost)] if lost else []
        if cut or before and not copies_text.whole(before):
            plain.append(copies_text.CUT_OFF)
        return {
            "text": text,
            "states": len(states),
            "earlier": len(earlier),
            "commits": has + lost,
            "cut": cut,
            "lacks": self._lacks((one for _, found in states for one in found), *plain),
        }

    def _about_old(self, piece: Piece) -> dict[str, str]:
        tip = self.work.commits[piece.tip]
        return self.about | {
            "kind": OLD,
            "name": copies_text.quoted(copies_allowed.safe(piece.name)),
            "commit": piece.tip,
            "tree": tip.tree,
            "base": piece.base,
            "line": piece.stands if piece.stands in self.lines else "",
            "when": str(int(piece.when)),
            "subject": copies_text.line(tip.said.partition("\n")[0]),
        }

    # --- files that are in no commit ---

    def _open(
        self, at: Checkout | None
    ) -> tuple[list[File], list[_Change], int, float]:
        """The open files of a folder, what changed in them, how much they are, and when the last one was changed."""
        found: list[File] = []
        twice: list[File] = []
        changes: list[_Change] = []
        has, last = 0, 0.0
        if not at or not at.unchanged(self.work.repo, scanning=True):
            return [], [], 0, 0
        for one in sorted(at.files):
            file, size, when = self._loose(at, one)
            last = max(last, when)
            if file.state != OUT and has + size > self.settings.piece_mb * 1_000_000:
                file = file._replace(state=OUT, why=self._full(size))
            has += size if file.state != OUT else 0
            found.append(file)
            # Identical raw bytes need no patch. They prove nothing about a missing clean filter.
            same = (file.mode, file.oid) == (one.was, one.before)
            if not (same and copies_text.unchecked(file)):
                changes.append(_Change(file, one.path, one.was, one.before))
            if one.oid:
                row = copies_pieces.Row(one.path, one.mode, one.oid, before=one.before)
                staged, has = self._within([(STAGED, row)], has)
                twice += staged
        if not at.unchanged(self.work.repo):
            return [], [], 0, 0
        return found + twice, changes, has, last

    def _loose(self, checkout: Checkout, one: Open) -> tuple[File, int, float]:
        """One file as it lies in the folder, its size, and when it was changed."""
        out = File(OPEN, one.how, "", "", OUT, "", copies_allowed.safe(one.path))
        if one.stands is not None:
            # Its own work is a matter of its own. Here counts the commit that it stands on.
            why = copies_allowed.why_not(one.path, PART, False)
            return out._replace(mode=PART, oid=one.stands, why=why), 0, 0
        limit, known = self.settings.file_mb, bool(one.before)
        at = checkout.root
        directory = checkout.stamp.directory if checkout.stamp else ()
        raw = open_file.read(at, one.path, limit, known=known, directory=directory)
        if raw.why in (open_file.UNREAD, open_file.LINK_ON_THE_WAY) or (
            not raw.mode and one.how not in (GONE, copies_pieces.UNCHECKED)
        ):
            checkout.incomplete(
                "An open file changed or could not be read. Keep the originals and try again"
            )
        if one.how == copies_pieces.UNCHECKED:
            # Never turn an unsuccessful comparison into a deletion, or trust a replacement link. If the
            # kind is unknown, even a picture's name can be a link. Name exclusions still apply.
            if (
                not raw.mode
                or raw.mode == copies_allowed.LINK
                or raw.why == open_file.UNREAD
            ):
                why = copies_allowed.why_not(one.path, copies_allowed.LINK, False)
                return out._replace(why=why or hidden_files.NOT_COMPARED), 0, raw.when
        if not raw.mode:
            return _gone(OPEN, one.path), 0, _gone_since(at / one.path)
        out = out._replace(mode=raw.mode)
        if raw.why:
            return out._replace(why=raw.why), 0, raw.when
        # The number that Git would give it.
        long = len(one.before or next(iter(self.work.commits), "")) == 64
        oid = copies_pieces.number(raw.data, long)

        def has(_oid: str, _most: int) -> bytes:
            return raw.data

        look = self.store.look(
            *(one.path, raw.mode, oid, limit, has),
            known=known,
        )
        found = out._replace(oid=oid, state=look.state, why=look.why, rest=look.rest)
        return found, len(raw.data), raw.when

    # --- the lines that changed ---

    def _write(self) -> None:
        """Write the texts. What changed is compared for many of them at once, and only a part of it waits in memory."""
        waits: list[tuple[_Job, list[int | str]]] = []
        with copies_compare.Comparison(self.store.root) as both:
            for job in self.jobs:
                room = min(self.settings.piece_mb * 1_000_000, copies_compare.MUCH)
                said: list[int | str] = []
                for one in job.changes:
                    its = self._sides(one)
                    if not isinstance(its, str) and (room := room - sum(map(len, its))) < 0:  # fmt: skip
                        its = "Its lines are not shown, because this text is too long already."
                    said.append(its if isinstance(its, str) else both.add(*its))
                waits.append((job, said))
                if both.full:
                    self._put(waits, both.lines())
                    waits.clear()
            self._put(waits, both.lines())

    def _sides(self, one: _Change) -> tuple[bytes, bytes] | str:
        """What a file was and what it is, both as they came through the gate. Or why its lines are not shown."""
        file = one.file
        if file.state == OUT:
            return f"Its lines are not shown: {file.why}"
        before = b""
        if one.before:
            limit, meant = self.settings.file_mb, file.where in _MEANT
            then = self.store.look(
                *(one.path, one.was, one.before, limit, self.blob),
                meant=meant,
                known=True,
                keep=False,
            )
            if then.state == OUT:
                return f"Its lines are not shown, because of what stood there before: {then.why}"
            before = then.text
        return before, self.store.text(file) if file.oid else b""

    def _put(
        self, waits: Iterable[tuple[_Job, list[int | str]]], lines: Mapping[int, str]
    ) -> None:
        for job, said in waits:
            text, last = job.said + PATCH, ""
            for (file, *_), its in zip(job.changes, said, strict=True):
                if file.where != last:
                    text += f"\n--- {copies_text.WHERE[file.where]}\n"
                    last = file.where
                its = its if isinstance(its, str) else lines.get(its, "")
                text += copies_text.change(file.path, file.how, its)
            self.store.put(f"{job.text}.txt", _bytes(text))


def _gone(where: str, path: str) -> File:
    """A file that is not there any more. If its name holds a secret, nobody can say which one it was."""
    clean = copies_allowed.safe(path)
    if clean != path:
        return File(where, GONE, "", "", OUT, copies_allowed.SAID, clean)
    return File(where, GONE, "", "", "", "", path)


def _gone_since(path: Path) -> float:
    """When a file went away, going by the folder that it was in: that one changed then at the earliest."""
    for at in path.parents:
        with suppress(OSError):
            return at.lstat().st_mtime
    return 0


# --- all of them ----------------------------------------------------------------------------------------------------------


def shown(at: Path) -> str:
    """A folder for somebody who reads it: the home folder is `~`."""
    at = _from_home(at)
    parts = (
        "[private name removed]" if copies_pieces.private_part(part) else part
        for part in at.parts
    )
    clean = copies_allowed.safe(str(Path(*parts)))
    # Two that differ only in what was taken out are still two.
    return clean if clean == str(at) else f"{clean} {_short(at)}"


def _from_home(at: Path) -> Path:
    with suppress(ValueError):
        return Path("~") / at.relative_to(Path.home())
    return at


def _short(at: Path) -> str:
    """The short number of a folder. It comes from its real name, so it is the same with each rule."""
    return _sign(os.fsencode(_from_home(at)))[:8]


def _again(name: str) -> str:
    """What the list calls a folder with the rule of today, going by what it was called before."""
    at = _where(name)
    if at.is_dir() or not credential_text.NOTE.search(name):
        return shown(at)
    # It is not there any more. Its number still is the one of its real name.
    return f"{copies_allowed.safe(name[:-9])}{name[-9:]}"


def _where(name: str) -> Path:
    """The folder that the list calls so. What was taken out of its name is written down nowhere, so it is looked for: only one
    folder has the same number, whichever rule has taken it out."""
    at = Path(name).expanduser()

    def seek(on: Path, rest: Sequence[str]) -> Path | None:
        if not rest:
            return on if _short(on) == name[-8:] else None
        if not credential_text.NOTE.search(rest[0]):
            return seek(on / rest[0], rest[1:])
        try:
            inside = sorted(
                one for one in on.iterdir() if one.is_dir(follow_symlinks=False)
            )
        except OSError:
            return None
        return next(filter(None, (seek(one, rest[1:]) for one in inside)), None)

    if not credential_text.NOTE.search(name):
        return at
    # Behind it stands the short number that keeps two such folders apart.
    return seek(Path(at.anchor), Path(str(at)[:-9]).parts[1:]) or at


type Proofs = dict[Path, tuple[hidden_files.IndexStamp, hidden_files.IndexStamp]]


class _Places(NamedTuple):
    main: dict[str, Path]
    """Each repository that a project knows, by its name in the list, with its main folder."""
    beside: list[str]
    """Those that lie beside one of them, and that no project knows."""
    titles: dict[str, str]
    """What the thread is called that works in a folder."""
    skipped: dict[Path, str]
    """Private candidates for which discovery must not open the Git folder."""
    checked: Proofs

    def current(self, name: str) -> bool:
        """The parent's index or the independent repository can change while other copies are written."""
        child = self.main[name]
        if child not in self.checked:
            return True
        try:
            valid = all(
                hidden_files.index_stamp(stamp.root) == stamp
                for stamp in self.checked[child]
            )
        except _ERRORS:
            valid = False
        if valid:
            return True
        self.skipped[child] = copies_pieces.UNCERTAIN
        del self.main[name]
        return False


def _projects(
    folder: Path, skipped: dict[Path, str] | None = None, checked: Proofs | None = None
) -> list[Path]:
    """The main folders visible to copies. A staged deletion can make a gitlink look like a separate project. Only a repository with its own
    `.git` folder proves that it is one: a gitfile may still point into the parent's modules after a removal. A folder that nobody can list
    stands for itself: the list says that it could not be read, and what was copied of it stays."""

    candidates: dict[Path, set[str]] = defaultdict(set)

    def excluded(repo: Path) -> bool:
        if copies_pieces.private_part(repo.name):
            for parent in repo.parents:
                if os.path.lexists(parent / ".git"):
                    candidates[parent].add(str(repo.relative_to(parent)))
                    return True
        return False

    try:
        inside = own_changes.checkouts(folder, exclude=excluded)
    except HarnessError:
        return [folder]
    found = [git.parent if git.name == ".git" else repo for repo, git in inside]
    for parent, names in candidates.items():
        try:
            owner, excluded_names = copies_pieces.ownership(parent, names)
        except _ERRORS:
            owner, excluded_names = None, set[str]()
        for name in sorted(names):
            child = parent / name
            if owner and name not in excluded_names:
                try:
                    dot = parity.checked_path(child / ".git")
                    if not dot.is_dir():
                        raise parity.UnsafeCheckout(dot)
                    parity.checked_checkout(child)
                    if checked is not None:
                        checked[child] = owner, hidden_files.index_stamp(child)
                    found.append(child)
                    continue
                except _ERRORS:
                    why = copies_pieces.UNCERTAIN
            else:
                why = copies_pieces.PRIVATE if owner else copies_pieces.UNCERTAIN
            if skipped is not None:
                skipped[child] = why
            if parent not in found:
                found.append(parent)
    return found


def _places(more: Collection[Path]) -> _Places:
    """All repositories of the projects and threads in T3, and of the folders that somebody names."""
    look = threads.look(0)
    known = look.threads if look else []
    at = {root for _, root in threads.for_work()[0]} | {*map(str, more)}
    at |= {one for thread in known for one in (thread.root, thread.folder) if one}
    at |= {left for _, left in look.moved.values() if left} if look else set()
    main: dict[str, Path] = {}
    skipped: dict[Path, str] = {}
    checked: Proofs = {}
    for folder_ in sorted(at):
        for found in _projects(Path(folder_), skipped, checked):
            main[shown(found)] = found
    beside: set[str] = set()
    for folder_ in {one.parent for one in main.values()}:
        with suppress(OSError):
            for one in sorted(folder_.iterdir()):
                if not one.is_symlink() and os.path.lexists(one / ".git"):
                    beside.update(map(shown, _projects(one, skipped, checked)))
    # The thread that a person talks to stands for the folder, and not a helper of it.
    last = sorted(known, key=lambda one: (not one.parent, one.last))
    titles = {one.folder: one.title for one in last if one.folder}
    for child in skipped:
        main.pop(shown(child), None)
    return _Places(main, sorted(beside - main.keys()), titles, skipped, checked)


def _settings(main: Path) -> tuple[Settings, list[str], list[str]]:
    """What a project says of its copy, its lasting lines, and what of it could not be read. Only the main folder says it:
    nobody widens it on a branch."""
    try:
        with workspace_policy.only_shows():
            settings = copies_allowed.validate(
                workspace_policy.load_section(main, SECTION)
            )
            line = migration_map.settings_of(main)
    except _ERRORS:
        said = "its settings could not be read, so old states and lasting lines that they name are not known"
        return Settings(), [], [said]
    lasting = [*settings.lines, *(line[key] for key in ("live", "qa") if line[key])]
    return settings, lasting, []


class _Answer(NamedTuple):
    """What the servers of one repository say at this moment, if somebody wants them asked."""

    at: float
    lines: dict[str, str]
    silent: list[str]


ASK_S: Final = 40.0
_ASKED_AT_ONCE: Final = 8


def _asked(
    mains: Mapping[str, Path], lasting: Mapping[str, list[str]], mine: Collection[str]
) -> dict[str, _Answer]:
    """Ask the servers of these repositories where their lines stand, several at once and all of them within `ASK_S`. One that
    does not answer keeps nothing back: then what is known counts."""

    def ask(name: str) -> _Answer:
        now = time.time()
        return _Answer(
            now, *copies_pieces.ask_servers(mains[name], lasting[name], mine)
        )

    with within(ASK_S), ThreadPoolExecutor(_ASKED_AT_ONCE) as pool:
        waits = {name: pool.submit(ask, name) for name in mains}
        found: dict[str, _Answer] = {}
        for name, one in waits.items():
            try:
                found[name] = one.result()
            except _ERRORS:
                found[name] = _Answer(0, {}, ["the server"])
    return found


def _one(
    store: _Store,
    name: str,
    main: Path,
    before: Row,
    titles: Mapping[str, str],
    told: Mapping[str, float] | None,
    mine: Collection[str],
    settings_: tuple[Settings, list[str], list[str]],
    answer: _Answer,
) -> tuple[Row, list[Path]]:
    """What the list needs to know of a repository, and the submodules in it."""
    settings, lasting, trouble = settings_
    was: Row = before.get("pieces", {})
    gone: Row = before.get("gone", {})
    lines: Row = before.get("below", {}) | before.get("lines", {})
    tips = {one["tip"] for one in (*was.values(), *gone.values()) if one["tip"]}
    # What was said last counts, by a server for each of its lines and by a person for the repository.
    known = copies_pieces.Known(
        before.get("asked", {})
        | {line: (oid, answer.at) for line, oid in answer.lines.items()},
        before.get("told", {}) if told is None else told,
    )
    work = copies_pieces.read(main, lasting, settings.old, known, mine, tips)
    writer = _Repo(store, name, work, settings, titles, before)
    found = writer.publish()
    if found is None:
        return before | {"trouble": [writer.coverage]}, work.inside
    now = time.time()
    gone = {key: one | {"since": now} for key, one in was.items()} | gone
    gone = {key: one for key, one in gone.items() if key not in found["pieces"]}
    for one in gone.values():
        one["reached"] = one.get("reached") or one["tip"] in work.reached
    row: Row = {
        "at": now,
        **found,
        "gone": gone,
        # What is gone can stand on a common line that nobody needs any more.
        "below": {key: one for key, one in lines.items() if key not in found["lines"]},
        "server": {line: [*stand] for line, stand in work.server.items()},
        "asked": known.lines,
        "told": known.told,
        "silent": answer.silent,
        "held": work.held,
        "others": work.others,
        "wanted": list(settings.paths),
        "trouble": [
            *trouble,
            *([writer.coverage] if writer.coverage else []),
            *(f"{one}: {LOST}" for one in work.lost),
            *(
                f"its server has moved {line} on to {oid[:12]}, which is not here, so all that stands on it was copied too. "
                "`git fetch` there makes this small again"
                for line, oid in work.moved.items()
            ),
        ],
    }
    return row, work.inside


def _chosen(places: _Places, only: Sequence[str]) -> list[str]:
    """The repositories that a call names, by a folder in them or by the end of their name."""
    if not only:
        return [*places.main]
    found: list[str] = []
    for one in only:
        inside = set(map(shown, _projects(Path(one).absolute())))
        its = [
            name
            for name in places.main
            if name in inside or f"/{name}".endswith(f"/{one}")
        ]
        if not its:
            raise HarnessError(
                "copies_project_unknown", detail={"known": len(places.main)}
            )
        found += its
    return list(dict.fromkeys(found))


NONE: Final = "none"


def _told(told: Collection[str], mains: Mapping[str, Path]) -> dict[str, list[str]]:
    """Which of these commits each repository has. One that none of them has is refused: whoever names it relies on it. With
    `NONE` what somebody said earlier is forgotten."""
    if NONE in told:
        if len(told) > 1:
            raise HarnessError("copies_commit_unknown")
        return dict.fromkeys(mains, [])
    found: dict[str, list[str]] = {}
    left = {*told}
    for name, main in mains.items() if told else ():
        with suppress(*_ERRORS):
            its = copies_pieces.behind(main, told)
            if its:
                found[name] = sorted({*its.values()})
            left -= its.keys()
    if left:
        raise HarnessError("copies_commit_unknown")
    return found


def write(
    config: paths.HarnessPaths,
    only: Sequence[str] = (),
    to: Path | None = None,
    told: Sequence[str] = (),
    ask: Sequence[str] = (),
) -> tuple[Path, Row]:
    """Bring the copy up to date, of all repositories or of some. The list goes over all of them either way. `ask` names the
    repositories whose server may be asked, or `ALL`. Nobody else is asked anything."""
    root, began = _root(config, to), time.time()
    with files.exclusive_lock(root / _LOCK, timeout_s=0):
        _put_in_place(root)
        before = state_of(root)
        if not before:
            # Nobody knows which rule a first run had that was cut off, so what it has left goes away.
            for part in _FOLDERS:
                _away(root / part)
        elif before["rule"] != RULE:
            before = _renewed(root, before)
        repos: dict[str, Row] = before.get("repos", {})
        now = {"form": FORM, "rule": RULE, "machine": platform.node()}
        store = _Store(root, before.get("seen", {}))
        # What was copied once goes on, also if no project knows it any more.
        more = [_where(one) for one in repos]
        more += [Path(one).absolute() for one in only if Path(one).is_dir()]
        places = _places(more)
        chosen = _chosen(places, only)
        asks = [*chosen] if ALL in ask else _chosen(places, ask) if ask else []
        chosen = [
            name for name in dict.fromkeys([*chosen, *asks]) if places.current(name)
        ]
        asks = [name for name in asks if name in places.main]
        at_server = _told(told, {name: places.main[name] for name in chosen})
        rows = machines.load(config) | machines.load(config, "helpers")
        node = platform.node()
        mine = {node, node.partition(".")[0], *rows}
        mine |= {str(row["ssh"]).rpartition("@")[2] for row in rows.values()}
        settings = {name: _settings(places.main[name]) for name in chosen}
        answers = _asked(
            {name: places.main[name] for name in asks},
            {name: settings[name][1] for name in asks},
            mine,
        )
        nobody = _Answer(0, {}, [])
        # The list grows by the submodules that are found on the way. Nobody knows them but the repository around them.
        done: set[str] = set()
        for name in chosen:
            done.add(name)
            was = repos.get(name, {})
            if not places.current(name):
                continue
            try:
                if shutil.disk_usage(root).free < FREE_GB * 1e9:
                    raise HarnessError("file_no_space")
                repos[name], inside = _one(
                    store,
                    name,
                    places.main[name],
                    was,
                    places.titles,
                    dict.fromkeys(at_server[name], began)
                    if name in at_server
                    else None,
                    mine,
                    settings[name],
                    answers.get(name, nobody),
                )
                its = {shown(at): at for at in inside}
                new = {one: at for one, at in its.items() if one not in settings}
                places.main.update(new)
                settings |= {one: _settings(at) for one, at in new.items()}
                ask_now = its if name in asks else {}
                ask_now = {one: at for one, at in ask_now.items() if one not in answers}
                if ask_now:
                    lasting = {one: settings[one][1] for one in ask_now}
                    answers |= _asked(ask_now, lasting, mine)
                    asks += ask_now
                # One whose turn was before has another one, because more is known of it now.
                chosen += [
                    one for one in its if one in new or one in ask_now.keys() & done
                ]
            except Exception as exc:
                # Whatever it is: the others have work too, and the list says it.
                repos[name] = _EMPTY | was | {"trouble": [_said(exc, bool(was))]}
        _left(store, repos, places, full=not only)
        missing = {
            name: copies_text.gather(one, lambda at: files.read_bytes(root / at))
            for name, one in repos.items()
        }
        words: Row = {
            "repos": dict(sorted(repos.items())),
            "unknown": places.beside,
            "waiting": sorted(places.main.keys() - repos.keys()),
        }
        state = now | _clean(words) | {"began": began, "at": time.time()}
        state["seen"] = store.seen
        # The list says that something is in the copy only when it is on the disk.
        _on_disk(root)
        _keep(root, state)
        store.put(copies_text.MISSING, _bytes(copies_text.every(state, missing)))
        said = _bytes(copies_text.listing(state))
        store.put(f"lists/{time.strftime('%Y-%m-%d')}.txt", said)
        files.atomic_write(root / copies_text.LIST, said)
    return root, state


def _keep(root: Path, state: Row) -> None:
    data = json.dumps(state, separators=(",", ":"), ensure_ascii=True)
    files.atomic_write(root / _STATE, data.encode())


def _on_disk(root: Path) -> None:
    """Wait until what was written is on the disk of the copy. Others on this machine have disks too, and their work."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        alone = getattr(ctypes.CDLL(None, use_errno=True), "syncfs", None)
        if alone is None:
            # A Mac can only write out all of them.
            os.sync()
        elif alone(fd):
            raise OSError(ctypes.get_errno(), "syncfs")
    finally:
        os.close(fd)


_PARTS: Final = (
    "pieces lines below old gone server others lacks shared kept asked told".split()
)
_EMPTY: Final[Row] = {
    **{key: {} for key in _PARTS},
    **{"at": 0, "held": 0, "may": 0},
    **{key: [] for key in ("wanted", "trouble", "silent")},
}


def _said(exc: Exception, was: bool) -> str:
    then = "It stands as it was copied last." if was else "Nothing of it was copied."
    if isinstance(exc, HarnessError) and exc.code == "file_no_space":
        return f"less than {FREE_GB} GB are free on the disk of the copy. {then}"
    code = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    return f"it could not be read ({code}). {then}"


def _left(store: _Store, repos: dict[str, Row], places: _Places, *, full: bool) -> None:
    """The pieces of a repository whose folder is gone are named with the others that are gone. One that holds nothing goes, such as a
    folder that was closed for a while and is no repository."""
    for child, why in places.skipped.items():
        if why == copies_pieces.UNCERTAIN:
            parent = next(
                (repos[shown(at)] for at in child.parents if shown(at) in repos), None
            )
            if parent is not None and why not in parent["trouble"]:
                parent["trouble"].append(why)
            elif parent is None and shown(child) not in repos:
                repos[shown(child)] = _EMPTY | {"trouble": [why]}
    for name, one in [*repos.items()]:
        if name in places.main:
            continue
        at = _where(name)
        if (why := places.skipped.get(at)) or (
            copies_pieces.private_part(at.name) and os.path.lexists(at)
        ):
            reason = why or copies_pieces.UNCERTAIN
            held = {
                key: _warn(store, piece, reason, earlier=one["at"])
                for key, piece in one["pieces"].items()
            }
            retained = ". Earlier copy retained" if held or one["gone"] else ""
            repos[name] = one | {
                "pieces": held,
                "excluded": f"Excluded repository {_short(at)}",
                "trouble": [reason + retained],
            }
        elif full and one["pieces"]:
            since = {"since": time.time(), "reached": False}
            gone = {key: piece | since for key, piece in one["pieces"].items()}
            repos[name] = one | {"pieces": {}, "gone": one["gone"] | gone}
        elif full and not any(one.get(key) for key in _EMPTY if key != "trouble"):
            del repos[name]
