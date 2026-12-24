"""The copy of this machine's unfinished work, as text that anyone can open.

It has every file version once and whole, by Git's number of it (`files/`), and for each piece of work a text to read and a
table that says which file goes where (`pieces/`). What several branches share and the server lacks stands in `lines/`, old
states in `old/`. `LIST.txt` says what there is and how much is missing, and `MISSING.txt` names all of that.

**What holds, wherever a run ends:**

1. Each file version of unfinished work is in the copy, or it is named there with the reason why not.
2. Nothing that the rule for secrets finds is in the copy, in no part of it. With another rule everything is looked at anew
   before anything else happens, also what is gone from this machine and what was cut before.
3. Nothing changes in a repository, not even its object store.
4. The list is written last. A run that was cut off leaves the old one, and all that it names is still there.

Only the folder of the copy is written to, and nothing of it goes away here but what a new rule no longer allows."""

import hashlib
import json
import os
import platform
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
_NOW: Final = ".now"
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
    """The folder of the copy, readable only for its owner. A repository would take what is in it along to others."""
    root = Path(os.path.abspath(to)) if to else folder(config)
    real = root.resolve()
    if any(os.path.lexists(at / ".git") for at in (real, *real.parents)):
        raise HarnessError("copies_folder_in_repository", paths=[root])
    if root.is_dir() and any(at.name[:1] != "." for at in root.iterdir()):
        if not (root / _STATE).is_file():
            raise HarnessError("copies_folder_not_empty", paths=[root])
    return files.ensure_private_dir(root, base=None if to else config.state)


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


class _Store:
    """Each file version once. What was found in one is remembered by its number, as long as the rule is the same."""

    def __init__(self, root: Path, seen: dict[str, list[Any]]) -> None:
        self.root, self.seen = root, seen
        self.have: set[str] = set()
        self.wrote = 0
        for at, _, names in os.walk(root / "files"):
            for name in names:
                if name.startswith("."):
                    # Whoever wrote it was cut off, and only one at a time writes here.
                    (Path(at) / name).unlink()
                else:
                    self.have.add(name)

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
        read: Callable[[str], bytes | None],
        *,
        meant: bool = False,
        keep: bool = True,
    ) -> _Look:
        """Whether this version may go in, and what is cut out of it. With `keep` it is in the copy afterwards. `meant` says
        that it is in a commit."""
        if why := copies_allowed.why_not(path, mode, meant):
            return _Look(OUT, why, 0)
        how = copies_allowed.way(path)
        mark = f"{oid}.{how}"
        said, size = self.seen.get(mark, (None, 0))
        whole, cut = f"{oid}.txt", f"{oid}{_CUTS}"
        lies = said in WHOLE and whole in self.have
        lies = lies or bool(said) and (not said.startswith(CUT) or cut in self.have)
        if said is None or keep and not lies:
            if size and (why := copies_allowed.too_large(size, limit)):
                return _Look(OUT, why, size)
            data = read(oid)
            if data is None:
                return _Look(OUT, "Git has lost it", 0)
            size = len(data)
            if why := copies_allowed.too_large(size, limit):
                self.seen[mark] = [None, size]
                return _Look(OUT, why, size)
            clean, said = copies_allowed.content(data, how)
            self.seen[mark] = [said, size]
            if keep and (said in WHOLE or said.startswith(CUT)):
                self._write(whole if said in WHOLE else cut, clean)
        if why := copies_allowed.too_large(size, limit):
            return _Look(OUT, why, size)
        if said.startswith(CUT):
            return _Look(copies_text.CUT, said.removeprefix(CUT), size)
        return _Look(IN if said in WHOLE else OUT, said, size)

    def text(self, one: File) -> bytes:
        """A version as it is in the copy."""
        end = _CUTS if one.state == copies_text.CUT else ".txt"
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
        said: dict[tuple[str, str], str] = {}
        away: list[str] = []
        ids = (name.removesuffix(".txt").removesuffix("-cut") for name in self.have)
        for oid in sorted({*ids}):
            said |= self._anew(oid, known.get(oid, set()), away)

        def now(one: File) -> File:
            if one.state not in _THERE:
                return one
            key = one.oid, copies_allowed.way(one.path)
            why = _why_not(one) or said.get(key, _AWAY)
            if why in WHOLE:
                return one._replace(state=IN, why=why)
            if not why.startswith(CUT):
                return one._replace(state=OUT, why=why)
            kinds = {*why.removeprefix(CUT).split(", ")}
            kinds |= {*one.why.split(", ")} if one.state == copies_text.CUT else set()
            may = [MAY] if MAY in why else []
            why = ", ".join([*sorted(kinds - {"", MAY}), *may])
            return one._replace(state=copies_text.CUT, why=why)

        for at in tables:
            name = str(at.relative_to(self.root))
            self.put(name, copies_text.with_rows(at.read_bytes(), now))
        for name in away:
            self.drop(name)

    def _anew(
        self, oid: str, ways: Collection[str], away: list[str]
    ) -> dict[tuple[str, str], str]:
        """What the rule of today says of one version, for each way in which it is read."""
        whole, cut = f"{oid}.txt", f"{oid}{_CUTS}"
        from_ = whole if whole in self.have else cut
        data = self._at(from_).read_bytes() if ways else b""
        said: dict[tuple[str, str], str] = {}
        for how in sorted(ways):
            clean, why = copies_allowed.content(data, how)
            if from_ == whole:
                self.seen[f"{oid}.{how}"] = [why, len(data)]
            elif why in WHOLE:
                why = CUT + why
            if why.startswith(CUT) and (from_ == whole or clean != data):
                self._write(cut, clean)
            said[oid, how] = why
        away += [whole] if not {*WHOLE} & {*said.values()} else []
        away += [cut] if not any(one.startswith(CUT) for one in said.values()) else []
        return said


_AWAY: Final = "it is no longer in the copy"
_CUTS: Final = "-cut.txt"
_THERE: Final = (IN, copies_text.CUT)


def _why_not(one: File) -> str:
    return copies_allowed.why_not(one.path, one.mode, one.where == COMMITTED)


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
        text = copies_text.safe(before)
        if piece := pieces.get(str(at.relative_to(root))):
            below = f"\n{copies_text.BELOW}\n" in text
            said = copies_text.verdict(piece["lacks"], below)
            text = said + text[text.find("\n") :]
        if found:
            text += f"{PATCH}\nThe rule for secrets has changed since. The table says what of its files is in the copy.\n"
        files.atomic_write(at, text.encode(errors="surrogateescape"), durable=False)


# --- one repository -------------------------------------------------------------------------------------------------------

_LOST: Final = "Git lacks a part of it, so its files could not be read"


def _bytes(text: str) -> bytes:
    return text.encode(errors="surrogateescape")


def _sign(*parts: bytes) -> str:
    return hashlib.sha256(b"\0".join(parts)).hexdigest()


def _how(row: copies_pieces.Row) -> str:
    return GONE if not row.oid else CHANGED if row.before else NEW


class _Job(NamedTuple):
    """A text that has to be written, because something in it is another one than last time."""

    text: str
    said: str
    files: list[File]
    rows: list[copies_pieces.Row]
    checkout: Checkout | None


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
        self.place = name.removeprefix("~/").strip("/") or "home"
        self.about = {"form": str(FORM), "repository": copies_text.quoted(name)}
        self.lines: Row = {}
        self.below: dict[str, dict[str, File]] = {}
        self.pieces: Row = {}
        self.weeks: dict[str, list[tuple[Piece, list[File]]]] = defaultdict(list)
        self.jobs: dict[Pair, list[_Job]] = defaultdict(list)

    def run(self) -> Row:
        repo, work = self.work.repo, self.work
        with object_batch(repo) as batch:

            def blob(oid: str) -> bytes | None:
                found = batch.request(oid)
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
            for job in self.jobs.pop(("", ""), []):
                self._write(job, {})
            for pair, said in copies_pieces.patches(repo, self.jobs):
                for job in self.jobs[pair]:
                    self._write(job, said or {})
        return {
            "pieces": self.pieces,
            "lines": self.lines,
            "old": old,
        }

    def _file(self, where: str, row: copies_pieces.Row) -> tuple[File, int]:
        if not row.oid:
            return File(where, GONE, "", "", "", "", row.path), 0
        size = self.settings.file_mb
        meant = where == COMMITTED
        look = self.store.look(
            row.path, row.mode, row.oid, size, self.blob, meant=meant
        )
        found = File(
            where, _how(row), row.mode, row.oid, look.state, look.why, row.path
        )
        return found, look.size

    def _line(self, line: str, found: list[File], lost: bool) -> None:
        """A commit of the common line. All that stand on it need its files, so there is no limit for all of them together."""
        one = self.work.shared[line]
        left = copies_text.missing(found) + [_LOST] * lost
        text = f"lines/{self.place}/{line[:12]}"
        may = copies_text.doubtful(found)
        said = copies_text.common(self.name, line, one.stands, one.base, left, may)
        said += copies_text.commits(self.work.commits, one.own)
        said += copies_text.names(found)
        about = self.about | {"commit": line, "tree": one.pair[1], "base": one.base}
        about["line"] = one.stands if one.stands in self.work.shared else ""
        self.store.put(f"{text}.txt", _bytes(said))
        self.store.put(f"{text}.files", copies_text.table(about, found))
        self.lines[line] = {"text": text, "lacks": self._lacks(found, *[_LOST] * lost)}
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
                found.append(File(KEPT, CHANGED, "", "", OUT, _LOST, "."))
            self.weeks[f"{year}-{week:02}"].append((piece, found))
            return
        # What is in no commit goes first: nobody else has it.
        loose, has, last = self._open(piece.checkout) if piece.checkout else ([], 0, 0)
        found = [*loose, *self._within(kept, has)[0]]
        plain = [_LOST] if rows is None else []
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
        job = _Job(text, said, found, rows or [], piece.checkout)
        self.jobs[piece.pair].append(job)

    def _row(self, piece: Piece, last: float) -> Row:
        """What the list says of a piece."""
        at = piece.checkout
        line = piece.stands if piece.stands in self.lines else ""
        said = self.work.commits[piece.own[0]].said if piece.own else ""
        mark = _sign(piece.kind.encode(), _bytes(piece.name))[:8]
        return {
            "kind": piece.kind,
            "name": copies_text.quoted(shown(Path(piece.name)))
            if piece.kind == FOLDER
            else copies_text.quoted(piece.name),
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
            "text": f"pieces/{self.place}/{copies_text.slug(piece.name)}-{mark}",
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
                    "name": copies_text.quoted(piece.name),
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

    def _open(self, at: Checkout) -> tuple[list[File], int, float]:
        """The open files of a folder, how much they are, and when the last one was changed."""
        found: list[File] = []
        has, last = 0, 0.0
        real = os.path.realpath(at.at)
        for one in sorted(at.files):
            file, data, when = self._loose(Path(real), one)
            last = max(last, when)
            if file.state != OUT and has + len(data) > self.settings.piece_mb * 1e6:
                file = file._replace(state=OUT, why=self._full(len(data)))
            has += len(data) if file.state != OUT else 0
            found.append(file)
            if one.oid:
                row = copies_pieces.Row(one.path, one.mode, one.oid, before=one.before)
                staged, has = self._within([(STAGED, row)], has)
                found += staged
        return sorted(found, key=lambda one: one.where != OPEN), has, last

    def _loose(self, at: Path, one: Open) -> tuple[File, bytes, float]:
        """One file as it lies in the folder. Nothing is opened that must not go in, and no link is followed."""
        out = File(OPEN, one.how, "", "", OUT, "", one.path)
        path = at / one.path
        if one.path.endswith("/"):
            why = "a repository of its own inside this one"
            return out._replace(mode=PART, why=why), b"", 0
        try:
            info = path.lstat()
        except FileNotFoundError, NotADirectoryError:
            return out._replace(how=GONE, state=""), b"", _gone_since(path)
        except OSError:
            return out._replace(why="it could not be read"), b"", 0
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
            return out._replace(why=why), b"", info.st_mtime
        try:
            data = os.readlink(os.fsencode(path)) if link else _plain(path)
        except OSError:
            return out._replace(why="it could not be read"), b"", info.st_mtime
        # The number that Git would give it. Some repositories have longer ones.
        long = len(one.before or next(iter(self.work.commits), "")) == 64
        number = hashlib.sha256 if long else hashlib.sha1
        oid = number(b"blob %d\0" % len(data) + data).hexdigest()
        look = self.store.look(one.path, mode, oid, limit, lambda _: data)
        found = out._replace(oid=oid, state=look.state, why=look.why)
        return found, data, info.st_mtime

    # --- the lines that changed ---

    def _write(self, job: _Job, patch: Mapping[str, str]) -> None:
        text = job.said + PATCH
        if loose := [one for one in job.files if one.where == OPEN]:
            text += f"\n--- {copies_text.WHERE[OPEN]}\n"
            text += self._between(job.checkout, loose)
        state = {one.path: one for one in job.files if one.where in (COMMITTED, KEPT)}
        for where in {one.where: "" for one in state.values()}:
            text += f"\n--- {copies_text.WHERE[where]}\n"
        for row in job.rows:
            one = state[row.path]
            said = patch.get(row.path, "")
            if one.state == copies_text.CUT or one.state == OUT:
                said = f"Its lines are not shown: {one.why}"
            elif row.before and not self._clean(row, one.where == COMMITTED):
                said = "Its lines are not shown, because of what stood there before."
            text += copies_text.change(row.path, one.how, said)
        self.store.put(f"{job.text}.txt", _bytes(text))

    def _clean(self, row: copies_pieces.Row, meant: bool) -> bool:
        """Whether nothing has to be cut out of what a file was before."""
        limit = self.settings.file_mb
        look = self.store.look(
            row.path, row.was, row.before, limit, self.blob, meant=meant, keep=False
        )
        return look.state == IN

    def _between(self, at: Checkout | None, loose: Sequence[File]) -> str:
        """The changed lines of files that are in no commit. Git compares them as they are in the copy, outside of the
        repository."""
        known = {one.path: one.before for one in at.files} if at else {}
        now = self.store.root / _NOW
        shutil.rmtree(now, ignore_errors=True)
        try:
            for side in "ab":
                files.ensure_private_dir(now / side, base=self.store.root)
            for n, one in enumerate(loose):
                if one.state in (IN, copies_text.CUT):
                    (now / f"b/{n:07}").write_bytes(self.store.text(one))
                if one.state == OUT or not (before := known.get(one.path)):
                    continue
                if data := self._before(one.path, before):
                    (now / f"a/{n:07}").write_bytes(data)
            how = "diff", "--no-index", *copies_pieces.COMPARE, "-p", "a", "b"
            with copies_pieces.asked(now, how, fine=(0, 1)) as answer:
                rows = copies_pieces.rows(answer)
                said = copies_pieces.lines_of(answer, rows)
        finally:
            shutil.rmtree(now, ignore_errors=True)
        text = ""
        for n, one in enumerate(loose):
            its = said.get(f"b/{n:07}") or said.get(f"a/{n:07}", "")
            if one.state == OUT:
                its = f"Its lines are not shown: {one.why}"
            text += copies_text.change(one.path, one.how, its)
        return text

    def _before(self, path: str, oid: str) -> bytes:
        """What a file was in the last commit, without what must not go in."""
        data = self.blob(oid) or b""
        if copies_allowed.too_large(len(data), self.settings.file_mb):
            return b""
        return copies_allowed.content(data, copies_allowed.way(path))[0]


def _gone_since(path: Path) -> float:
    """When a file went away, going by the folder that it was in: that one changed then at the earliest."""
    for at in path.parents:
        with suppress(OSError):
            return at.lstat().st_mtime
    return 0


def _plain(path: Path) -> bytes:
    """A file and nothing else, also if somebody puts a link or a pipe in its place at this moment."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with open(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError
        return file.read()


# --- all of them ----------------------------------------------------------------------------------------------------------


def shown(at: Path) -> str:
    """A folder for somebody who reads it: the home folder is `~`."""
    with suppress(ValueError):
        return str(Path("~") / at.relative_to(Path.home()))
    return str(at)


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
    told: Mapping[str, float],
    mine: Collection[str],
    settings_: tuple[Settings, list[str], list[str]],
    answer: _Answer,
) -> Row:
    settings, lasting, trouble = settings_
    was: Row = before.get("pieces", {})
    gone: Row = before.get("gone", {})
    tips = {one["tip"] for one in (*was.values(), *gone.values()) if one["tip"]}
    # What was said last counts, by a server for each of its lines and by a person for the repository.
    known = copies_pieces.Known(
        before.get("asked", {})
        | {line: (oid, answer.at) for line, oid in answer.lines.items()},
        told or before.get("told", {}),
    )
    work = copies_pieces.read(main, lasting, settings.old, known, mine, tips)
    found = _Repo(store, name, work, settings, titles, was).run()
    now = time.time()
    gone = {key: one | {"since": now} for key, one in was.items()} | gone
    gone = {key: one for key, one in gone.items() if key not in found["pieces"]}
    for one in gone.values():
        one["reached"] = one.get("reached") or one["tip"] in work.reached
    return {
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
        "trouble": trouble + [f"{one}: {_LOST}" for one in work.lost],
    }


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


def _told(told: Collection[str], mains: Mapping[str, Path]) -> dict[str, list[str]]:
    """Which of these commits each repository has. One that none of them has is refused: whoever names it relies on it."""
    found: dict[str, list[str]] = {}
    left = {*told}
    for name, main in mains.items() if told else ():
        with suppress(*_ERRORS):
            its = copies_pieces.behind(main, told)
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
        # What was copied once goes on, also if no project knows it any more.
        more = [Path(one).expanduser() for one in repos]
        more += [Path(one).absolute() for one in only if Path(one).is_dir()]
        places = _places(more)
        chosen = _chosen(places, only)
        asks = chosen if ALL in ask else _chosen(places, ask) if ask else []
        chosen = list(dict.fromkeys([*chosen, *asks]))
        at_server = _told(told, {name: places.main[name] for name in chosen})
        store = _Store(root, before.get("seen", {}))
        if before and before["rule"] != RULE:
            store.again()
            for one in repos.values():
                _counted_again(root, one)
            _texts_again(root, repos)
            for one in repos.values():
                one["pieces"] = {
                    key: piece | {"sign": ""} for key, piece in one["pieces"].items()
                }
        rows = machines.load(config)
        mine = {"localhost", platform.node(), *rows}
        mine |= {str(row["ssh"]).rpartition("@")[2] for row in rows.values()}
        settings = {name: _settings(places.main[name]) for name in chosen}
        answers = _asked(
            {name: places.main[name] for name in asks},
            {name: settings[name][1] for name in asks},
            mine,
        )
        nobody = _Answer(0, {}, [])
        for name in chosen:
            was = repos.get(name, {})
            try:
                if shutil.disk_usage(root).free < FREE_GB * 1e9:
                    raise HarnessError("file_no_space")
                repos[name] = _one(
                    store,
                    name,
                    places.main[name],
                    was,
                    places.titles,
                    dict.fromkeys(at_server.get(name, ()), began),
                    mine,
                    settings[name],
                    answers.get(name, nobody),
                )
            except _ERRORS as exc:
                repos[name] = _EMPTY | was | {"trouble": [_said(exc, bool(was))]}
        if not only:
            _left(repos, places)
        missing = {
            name: copies_text.gather(one, lambda at: (root / at).read_bytes())
            for name, one in repos.items()
        }
        state = {
            "form": FORM,
            "rule": RULE,
            "began": began,
            "at": time.time(),
            "machine": platform.node(),
            "repos": dict(sorted(repos.items())),
            "unknown": places.beside,
            "waiting": sorted(places.main.keys() - repos.keys()),
            "seen": store.seen,
        }
        # The list says that something is in the copy only when it is on the disk.
        os.sync()
        data = json.dumps(state, separators=(",", ":"), ensure_ascii=True)
        files.atomic_write(root / _STATE, data.encode())
        store.put(copies_text.MISSING, _bytes(copies_text.every(state, missing)))
        said = _bytes(copies_text.listing(state))
        store.put(f"lists/{time.strftime('%Y-%m-%d')}.txt", said)
        files.atomic_write(root / copies_text.LIST, said)
    return root, state


def _counted_again(root: Path, repo: Row) -> None:
    """How much each piece lacks, after its table says something else."""
    for part in ("pieces", "lines", "old", "gone"):
        for one in repo[part].values():
            with suppress(OSError):
                its = copies_text.rows((root / f"{one['text']}.files").read_bytes())
                plain = {said: n for said, n in one["lacks"].items() if "*" not in said}
                one["lacks"] = plain | copies_text.lacks(copies_text.reasons(its))


_PARTS: Final = "pieces lines old gone server others lacks shared asked told".split()
_EMPTY: Final[Row] = {
    **{key: {} for key in _PARTS},
    **{"at": 0, "held": 0, "may": 0, "wanted": [], "trouble": [], "silent": []},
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
        if name not in places.main and one["pieces"]:
            since = {"since": time.time(), "reached": False}
            gone = {key: piece | since for key, piece in one["pieces"].items()}
            repos[name] = one | {"pieces": {}, "gone": one["gone"] | gone}
