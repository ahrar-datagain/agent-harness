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
import stat
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import date
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    copies_allowed,
    copies_compare,
    copies_pieces,
    copies_text,
    files,
    machines,
    migration_map,
    own_changes,
    paths,
    threads,
    workspace_policy,
)
from harness_core.copies_allowed import (
    CUT,
    LINK,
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
    r"files|pieces|lines|old|lists|\.now|\.lock(\.turn)?"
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
    if any(at.is_symlink() for name, at in inside.items() if _OURS.fullmatch(name)):
        raise HarnessError("copies_folder_has_link", paths=[root])
    return files.ensure_private_dir(root, base=None if to else config.state)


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
        self.have: set[str] = set()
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

    def _write(self, name: str, data: bytes) -> None:
        at = self._at(name)
        files.ensure_private_dir(at.parent, base=self.root)
        files.atomic_write(at, data, durable=False)
        self.have.add(name)
        self.wrote += len(data)

    def put(self, name: str, data: bytes) -> None:
        """A text or a table. One that is the same as before is not written."""
        at = self.root / name
        files.ensure_private_dir(at.parent, base=self.root)
        if not at.is_file() or at.read_bytes() != data:
            files.atomic_write(at, data, durable=False)
            self.wrote += len(data)

    def drop(self, name: str) -> None:
        if name in self.have:
            self._at(name).unlink(missing_ok=True)
            self.have.discard(name)

    def look(
        self,
        path: str,
        mode: str,
        oid: str,
        limit: float,
        read: Read,
        *,
        meant: bool = False,
        keep: bool = True,
    ) -> _Look:
        """The gate. Nothing of a file is written or shown that did not come through here. First its name is asked, then its
        size, before anything is read, and then what is in it.

        With `keep` it lies in the copy afterwards, and without it the answer has the text. `meant` says that it is in a
        commit."""
        if why := copies_allowed.why_not(path, mode, meant):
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
            text = self._at(name).read_bytes()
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
            self.seen[mark] = [said, size, *[rest] * bool(rest)]
            name = self._named(oid, said)
            if keep and name:
                self._write(name, text)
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
        return self._at(one.oid + end).read_bytes()

    def again(self) -> None:
        """Look at everything that is here with the rule of today: at the name, the kind and the content, and also at what was
        cut before. The tables say under which names a version is known. One that none of them names goes away.

        First they say what will be there, and then the rest goes away. So a run that was cut off can begin anew."""
        tables = [
            at
            for part in ("pieces", "lines", "old")
            for at in sorted((self.root / part).rglob("*.files"))
        ]
        known: dict[str, set[str]] = defaultdict(set)
        for at in tables:
            for one in copies_text.rows(at.read_bytes()):
                if one.state in _THERE and not _why_not(one):
                    known[one.oid].add(copies_allowed.way(one.path))
        self.seen.clear()
        said: dict[tuple[str, str], tuple[str, str]] = {}
        away: list[str] = []
        ids = (name.removesuffix(".txt").removesuffix("-cut") for name in self.have)
        for oid in sorted({*ids}):
            said |= self._anew(oid, known.get(oid, set()), away)

        def now(one: File) -> File:
            if one.how == GONE and one.state != OUT:
                return _gone(one.where, one.path)
            return again(one)._replace(path=copies_allowed.safe(one.path))

        def again(one: File) -> File:
            if one.state not in _THERE:
                return one
            key = one.oid, copies_allowed.way(one.path)
            why, rest = said.get(key, (_AWAY, ""))
            why = _why_not(one) or why
            if why in WHOLE:
                return one._replace(state=IN, why=why, rest="")
            if not why.startswith(CUT):
                return one._replace(state=OUT, why=why, rest="")
            kinds = {*why.removeprefix(CUT).split(", ")}
            kinds |= {*one.why.split(", ")} if one.state == copies_text.CUT else set()
            may = [MAY] if MAY in why else []
            why = ", ".join([*sorted(kinds - {"", MAY}), *may])
            return one._replace(state=copies_text.CUT, why=why, rest=rest)

        for at in tables:
            name = str(at.relative_to(self.root))
            self.put(name, copies_text.with_rows(at.read_bytes(), now))
        for name in away:
            self.drop(name)

    def _anew(
        self, oid: str, ways: Collection[str], away: list[str]
    ) -> dict[tuple[str, str], tuple[str, str]]:
        """What the rule of today says of one version, for each way in which it is read, and the number of what is left."""
        whole, cut = f"{oid}.txt", f"{oid}{CUTS}"
        from_ = whole if whole in self.have else cut
        data = self._at(from_).read_bytes() if ways else b""
        said: dict[tuple[str, str], tuple[str, str]] = {}
        for how in sorted(ways):
            clean, why = copies_allowed.content(data, how)
            if from_ == cut and why in WHOLE:
                why = CUT + why
            rest = self._rest(oid, clean, why)
            if from_ == whole:
                self.seen[f"{oid}.{how}"] = [why, len(data), *[rest] * bool(rest)]
            if why.startswith(CUT) and (from_ == whole or clean != data):
                self._write(cut, clean)
            said[oid, how] = why, rest
        now = {why for why, _ in said.values()}
        away += [whole] if not {*WHOLE} & now else []
        away += [cut] if not any(one.startswith(CUT) for one in now) else []
        return said


_AWAY: Final = "it is no longer in the copy"
CUTS: Final = "-cut.txt"
_THERE: Final = (IN, copies_text.CUT)
_MEANT: Final = (COMMITTED, UNDER)
"""Files of commits. Whoever commits a file means it for others."""


def _why_not(one: File) -> str:
    return copies_allowed.why_not(one.path, one.mode, one.where in _MEANT)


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


def _names_again(root: Path, repos: Mapping[str, Row]) -> dict[str, Row]:
    """What the last run wrote down, with the rule of today. Our own files are called after branches and folders, so they may
    get another name too."""
    done: dict[str, Row] = {}
    for name, repo in repos.items():
        clean: Row = _clean(repo)
        name = shown(Path(name).expanduser())
        place = _place(name)
        for part in ("pieces", "gone", "lines", "old"):
            rows: dict[str, Row] = {}
            for key, was in repo[part].items():
                one: Row = _clean(was)
                kind, _, last = was["text"].partition("/")
                last = last.rpartition("/")[2]
                if one.get("name") != was.get("name"):
                    last = f"{copies_text.slug(one['name'])}-{was['text'][-8:]}"
                one["text"] = text = f"{kind}/{place}/{last}"
                if text != was["text"]:
                    files.ensure_private_dir((root / text).parent, base=root)
                    for end in (".txt", ".files"):
                        with suppress(FileNotFoundError):
                            (root / f"{was['text']}{end}").replace(
                                root / f"{text}{end}"
                            )
                rows[text if key == was["text"] else key] = one
            clean[part] = rows
        done[name] = clean
    # An empty folder can still have the old name.
    for at, _, _ in os.walk(root, topdown=False):
        if copies_allowed.safe(its := os.path.relpath(at, root)) != its:
            with suppress(OSError):
                Path(at).rmdir()
    return done


def _place(name: str) -> str:
    """The folder of a repository in the copy."""
    return name.removeprefix("~/").strip("/") or "home"


def _texts_again(root: Path, repos: Mapping[str, Row]) -> None:
    """Take the lines of files out of all texts, and what the rule of today finds out of the rest. Those of today are written
    anew in the same run. The earlier ones still have their tables and files."""
    pieces = {
        f"{one['text']}.txt": one
        for repo in repos.values()
        for part in ("pieces", "gone")
        for one in repo[part].values()
    }
    for at in sorted(root.rglob("*.txt")):
        if at.relative_to(root).parts[0] == "files":
            continue
        before, found, _ = at.read_text(errors="surrogateescape").partition(PATCH)
        text = copies_allowed.safe(before)
        if piece := pieces.get(str(at.relative_to(root))):
            below = f"\n{copies_text.BELOW}\n" in text
            said = copies_text.verdict(piece["lacks"], below)
            text = said + text[text.find("\n") :]
        if found:
            text += f"{PATCH}\nThe rule for secrets has changed since. The table says what of its files is in the copy.\n"
        files.atomic_write(at, text.encode(errors="surrogateescape"), durable=False)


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


class _Repo:
    """One repository on its way into the copy."""

    def __init__(
        self,
        store: _Store,
        name: str,
        work: Work,
        settings: Settings,
        titles: Mapping[str, str],
        before: Mapping[str, Row],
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
            old = {week: self._week(week) for week in sorted(self.weeks)}
            self._write()
        return {
            "pieces": self.pieces,
            "lines": self.lines,
            "old": old,
        }

    def _file(self, where: str, row: copies_pieces.Row) -> tuple[File, int]:
        if not row.oid:
            return _gone(where, row.path), 0
        size = self.settings.file_mb
        meant = where in _MEANT
        look = self.store.look(
            row.path, row.mode, row.oid, size, self.blob, meant=meant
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
            if where == main
        ]
        found = [*loose, *rest]
        plain = [LOST] if rows is None else []
        if piece.checkout and piece.checkout.trouble:
            plain.append(f"its open files ({piece.checkout.trouble})")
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
        said = copies_text.head(
            row,
            plain + copies_text.missing(found),
            copies_text.missing(one for path, one in below if path not in own),
            copies_text.doubtful(found),
        )
        said += copies_text.commits(self.work.commits, piece.own)
        said += copies_text.names(found)
        table = copies_text.table(about, found)
        row["sign"] = _sign(RULE.encode(), _bytes(said), table)
        text = row["text"]
        self.pieces[text] = row
        self.store.put(f"{text}.files", table)
        if self.before.get(text, {}).get("sign") == row["sign"]:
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
            "thread": copies_text.line(self.titles.get(os.path.realpath(at.at), ""))
            if at
            else "",
            "folder": copies_text.quoted(shown(at.at)) if at else "",
            "busy": at.busy if at else "",
            "text": f"pieces/{self.place}/{copies_text.slug(name)}-{mark}",
        }

    def _week(self, week: str) -> Row:
        text = f"old/{self.place}/{week}"
        states = sorted(self.weeks[week], key=lambda one: (-one[0].when, one[0].name))
        said = copies_text.states(self.name, week, self.work.commits, states)
        tables = [
            copies_text.table(
                self.about
                | {
                    "kind": OLD,
                    "name": copies_text.quoted(copies_allowed.safe(piece.name)),
                    "commit": piece.tip,
                    "tree": self.work.commits[piece.tip].tree,
                    "base": piece.base,
                    "line": piece.stands if piece.stands in self.lines else "",
                },
                found,
            )
            for piece, found in states
        ]
        self.store.put(f"{text}.txt", _bytes(said))
        self.store.put(f"{text}.files", b"\n".join(tables))
        lacks = self._lacks(one for _, found in states for one in found)
        return {"text": text, "states": len(states), "lacks": lacks}

    # --- files that are in no commit ---

    def _open(
        self, at: Checkout | None
    ) -> tuple[list[File], list[_Change], int, float]:
        """The open files of a folder, what changed in them, how much they are, and when the last one was changed."""
        found: list[File] = []
        twice: list[File] = []
        changes: list[_Change] = []
        has, last = 0, 0.0
        real = Path(os.path.realpath(at.at)) if at else Path()
        for one in sorted(at.files) if at else ():
            file, size, when = self._loose(real, one)
            last = max(last, when)
            if file.state != OUT and has + size > self.settings.piece_mb * 1_000_000:
                file = file._replace(state=OUT, why=self._full(size))
            has += size if file.state != OUT else 0
            found.append(file)
            changes.append(_Change(file, one.path, one.was, one.before))
            if one.oid and one.mode != PART:
                row = copies_pieces.Row(one.path, one.mode, one.oid, before=one.before)
                staged, has = self._within([(STAGED, row)], has)
                twice += staged
        return found + twice, changes, has, last

    def _loose(self, at: Path, one: Open) -> tuple[File, int, float]:
        """One file as it lies in the folder, its size, and when it was changed. Nothing is opened that must not go in, and no
        link is followed."""
        out = File(OPEN, one.how, "", "", OUT, "", copies_allowed.safe(one.path))
        path = at / one.path
        if one.mode == PART:
            # Its own work is a matter of its own. Here counts the commit that it stands on.
            why = copies_allowed.why_not(one.path, PART, False)
            return out._replace(mode=PART, oid=one.oid, why=why), 0, 0
        if one.path.endswith("/"):
            why = "a repository of its own inside this one, and no submodule"
            return out._replace(mode=PART, why=why), 0, 0
        try:
            info = path.lstat()
        except FileNotFoundError, NotADirectoryError:
            return _gone(OPEN, one.path), 0, _gone_since(path)
        except OSError:
            return out._replace(why="it could not be read"), 0, 0
        if one.how == GONE and stat.S_ISDIR(info.st_mode):
            # A folder has taken its place. What is in it has rows of its own.
            return _gone(OPEN, one.path), 0, _gone_since(path)
        link = stat.S_ISLNK(info.st_mode)
        mode = LINK if link else "100755" if info.st_mode & 0o100 else "100644"
        out = out._replace(mode=mode)
        limit = self.settings.file_mb
        why = copies_allowed.why_not(one.path, mode, False)
        if not why and not link and not stat.S_ISREG(info.st_mode):
            why = "no file, or a repository of its own"
        why = why or copies_allowed.too_large(info.st_size, limit)
        if why or os.path.realpath(path.parent) != str(path.parent):
            why = why or "a link leads to its folder"
            return out._replace(why=why), 0, info.st_mtime
        try:
            # It can grow at this moment.
            most = int(limit * 1_000_000) + 1
            data = os.readlink(os.fsencode(path)) if link else _plain(path, most)
        except OSError:
            return out._replace(why="it could not be read"), 0, info.st_mtime
        # The number that Git would give it.
        long = len(one.before or next(iter(self.work.commits), "")) == 64
        oid = copies_pieces.number(data, long)

        def has(_oid: str, most: int) -> bytes | int:
            return data if len(data) <= most else len(data)

        look = self.store.look(one.path, mode, oid, limit, has)
        found = out._replace(oid=oid, state=look.state, why=look.why, rest=look.rest)
        return found, len(data), info.st_mtime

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


def _plain(path: Path, most: int) -> bytes:
    """So much of a file and of nothing else, also if somebody puts a link or a pipe in its place at this moment."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with open(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError
        return file.read(most)


# --- all of them ----------------------------------------------------------------------------------------------------------


def shown(at: Path) -> str:
    """A folder for somebody who reads it: the home folder is `~`."""
    with suppress(ValueError):
        at = Path("~") / at.relative_to(Path.home())
    clean = copies_allowed.safe(str(at))
    # Two that differ only in what was taken out are still two.
    return clean if clean == str(at) else f"{clean} {_sign(os.fsencode(at))[:8]}"


class _Places(NamedTuple):
    main: dict[str, Path]
    """Each repository that a project knows, by its name in the list, with its main folder."""
    beside: list[str]
    """Those that lie beside one of them, and that no project knows."""
    titles: dict[str, str]
    """What the thread is called that works in a folder."""


def _main(repo: Path, git: Path) -> Path:
    return git.parent if git.name == ".git" else repo


def _places(more: Collection[Path]) -> _Places:
    """All repositories of the projects and threads in T3, and of the folders that somebody names."""
    look = threads.look(0)
    known = look.threads if look else []
    at = {root for _, root in threads.for_work()[0]} | {*map(str, more)}
    at |= {one for thread in known for one in (thread.root, thread.folder) if one}
    at |= {left for _, left in look.moved.values() if left} if look else set()
    main: dict[str, Path] = {}
    for folder_ in sorted(at):
        for repo, git in own_changes.checkouts(Path(folder_)):
            found = _main(repo, git)
            main[shown(found)] = found
    beside: set[str] = set()
    for folder_ in {one.parent for one in main.values()}:
        with suppress(OSError):
            for one in sorted(folder_.iterdir()):
                if os.path.lexists(one / ".git") and not one.is_symlink():
                    for repo, git in own_changes.checkouts(one):
                        beside.add(shown(_main(repo, git)))
    # The thread that a person talks to stands for the folder, and not a helper of it.
    last = sorted(known, key=lambda one: (not one.parent, one.last))
    titles = {one.folder: one.title for one in last if one.folder}
    return _Places(main, sorted(beside - main.keys()), titles)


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
    tips = {one["tip"] for one in (*was.values(), *gone.values()) if one["tip"]}
    # What was said last counts, by a server for each of its lines and by a person for the repository.
    known = copies_pieces.Known(
        before.get("asked", {})
        | {line: (oid, answer.at) for line, oid in answer.lines.items()},
        before.get("told", {}) if told is None else told,
    )
    work = copies_pieces.read(main, lasting, settings.old, known, mine, tips)
    found = _Repo(store, name, work, settings, titles, was).run()
    now = time.time()
    gone = {key: one | {"since": now} for key, one in was.items()} | gone
    gone = {key: one for key, one in gone.items() if key not in found["pieces"]}
    for one in gone.values():
        one["reached"] = one.get("reached") or one["tip"] in work.reached
    row = {
        "at": now,
        **found,
        "gone": gone,
        "server": {line: [*stand] for line, stand in work.server.items()},
        "asked": known.lines,
        "told": known.told,
        "silent": answer.silent,
        "held": work.held,
        "others": work.others,
        "wanted": list(settings.paths),
        "trouble": [
            *trouble,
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
        inside = {
            shown(_main(*it)) for it in own_changes.checkouts(Path(one).absolute())
        }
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
        before = state_of(root)
        repos: dict[str, Row] = before.get("repos", {})
        now = {"form": FORM, "rule": RULE, "machine": platform.node()}
        store = _Store(root, before.get("seen", {}))
        # A first run that was cut off has left files and no word of the rule that it had.
        if before.get("rule") != RULE:
            store.again()
            repos = _names_again(root, repos)
            for one in repos.values():
                _counted_again(root, one)
            _texts_again(root, repos)
            for one in repos.values():
                one["pieces"] = {
                    key: piece | {"sign": ""} for key, piece in one["pieces"].items()
                }
            # From here on nothing that the new rule finds lies anywhere, wherever this run ends. It says so only when that is on
            # the disk, because nobody looks again afterwards.
            if before:
                _on_disk(root)
                _keep(root, before | now | {"repos": repos, "seen": store.seen})
        # What was copied once goes on, also if no project knows it any more.
        more = [Path(one).expanduser() for one in repos]
        more += [Path(one).absolute() for one in only if Path(one).is_dir()]
        places = _places(more)
        chosen = _chosen(places, only)
        asks = chosen if ALL in ask else _chosen(places, ask) if ask else []
        chosen = list(dict.fromkeys([*chosen, *asks]))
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
        for name in chosen:
            was = repos.get(name, {})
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
                    settings.get(name) or _settings(places.main[name]),
                    answers.get(name, nobody),
                )
                for at in inside:
                    if (one := shown(at)) not in chosen:
                        places.main[one] = at
                        chosen.append(one)
            except _ERRORS as exc:
                repos[name] = _EMPTY | was | {"trouble": [_said(exc, bool(was))]}
        if not only:
            _left(repos, places)
        missing = {
            name: copies_text.gather(one, lambda at: (root / at).read_bytes())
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


def _counted_again(root: Path, repo: Row) -> None:
    """How much each piece lacks, after its table says something else."""
    for part in ("pieces", "lines", "old", "gone"):
        for one in repo[part].values():
            with suppress(OSError):
                its = copies_text.rows((root / f"{one['text']}.files").read_bytes())
                plain = {said: n for said, n in one["lacks"].items() if "*" not in said}
                one["lacks"] = plain | copies_text.lacks(copies_text.reasons(its))


_PARTS: Final = (
    "pieces lines old gone server others lacks shared kept asked told".split()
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


def _left(repos: dict[str, Row], places: _Places) -> None:
    """The pieces of a repository whose folder is gone are named with the others that are gone."""
    for name, one in repos.items():
        there = name in places.main or os.path.lexists(Path(name).expanduser() / ".git")
        if not there and one["pieces"]:
            since = {"since": time.time(), "reached": False}
            gone = {key: piece | since for key, piece in one["pieces"].items()}
            repos[name] = one | {"pieces": {}, "gone": one["gone"] | gone}
