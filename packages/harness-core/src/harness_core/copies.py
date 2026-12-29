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

ALL: Final = "all"
_STATE: Final = "state.json"
_LOCK: Final = ".lock"
_OURS: Final = re.compile(
    r"files|pieces|lines|old|lists|\.now|\.new|\.old|\.lock(\.turn)?"
    r"|(\.)?(state\.json|LIST\.txt|MISSING\.txt)(?(2)\.\w+\.tmp)"
)
_HALF: Final = re.compile(r"\..+\.\w+\.tmp")
_ERRORS: Final = HarnessError, OSError, ValueError


def folder(config: paths.HarnessPaths) -> Path:
    return (
        config.state / f"copies-{FORM}" / (copies_text.slug(platform.node()) or "here")
    )


def look(config: paths.HarnessPaths, to: Path | None = None) -> tuple[Path, Row]:
    root = to.absolute() if to else folder(config)
    return root, state_of(root) if root.is_dir() else {}


def _root(config: paths.HarnessPaths, to: Path | None) -> Path:
    root = Path(os.path.abspath(to)) if to else folder(config)
    if in_repository(root.resolve()):
        raise HarnessError("copies_folder_in_repository", paths=[root])
    inside = {at.name: at for at in root.iterdir()} if root.is_dir() else {}
    begun = _LOCK in inside or f"{_LOCK}.turn" in inside
    if inside and _STATE not in inside:
        if not begun or not all(map(_OURS.fullmatch, inside)):
            raise HarnessError("copies_folder_not_empty", paths=[root])
    for name, at in inside.items():
        if _OURS.fullmatch(name) and (link := _link_in(at)):
            raise HarnessError("copies_folder_has_link", paths=[link])
    return files.ensure_private_dir(root, base=None if to else config.state)


def _link_in(at: Path) -> Path | None:
    if at.is_symlink():
        return at
    for on, folders, names in os.walk(at):
        for name in (*folders, *names):
            if os.path.islink(link := os.path.join(on, name)):
                return Path(link)
    return None


def in_repository(real: Path) -> bool:

    def bare(at: Path) -> bool:
        return (at / "HEAD").is_file() and all(
            (at / one).is_dir() for one in ("objects", "refs")
        )

    return any(os.path.lexists(at / ".git") or bare(at) for at in (real, *real.parents))


def state_of(root: Path) -> Row:
    found = cast(Row, files.read_state(root / _STATE))
    if found and found.get("form") != FORM:
        raise HarnessError("copies_form_changed", paths=[root])
    return found


class _Look(NamedTuple):
    state: str
    why: str
    size: int
    rest: str = ""
    text: bytes = b""


type Read = Callable[[str, int], bytes | int | None]


class _Store:
    def __init__(self, root: Path, seen: dict[str, list[Any]]) -> None:
        self.root, self.seen = root, seen
        self.took: dict[tuple[str, str], tuple[str, str]] = {}
        self.have: set[str] = set()
        self.pending: set[str] | None = None
        self.wrote = 0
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
        if why := copies_allowed.why_not(path, mode, meant, known):
            return _Look(OUT, why, 0)
        how = copies_allowed.way(path)
        mark = f"{oid}.{how}"
        said, size, *more = self.seen.get(mark, [None, 0])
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
        if said is None:
            return ""
        return oid + CUTS if said.startswith(CUT) else f"{oid}.txt" * (said in WHOLE)

    @staticmethod
    def _rest(oid: str, clean: bytes, said: str) -> str:
        long = len(oid) == 64
        return copies_pieces.number(clean, long) if said.startswith(CUT) else ""

    def text(self, one: File) -> bytes:
        end = CUTS if one.state == copies_text.CUT else ".txt"
        return self._read(one.oid + end)

    def take(self, was: Path, one: File) -> File:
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
        files.ensure_private_dir(self._at(name).parent, base=self.root)
        try:
            os.link(at, self._at(name), follow_symlinks=False)
        except OSError:
            return False
        self.have.add(name)
        return True


_AWAY: Final = "it is no longer in the copy"
_OTHER_NOW: Final = "An open file changed or could not be read. Keep the originals and try again"  # fmt: skip
CUTS: Final = "-cut.txt"
_THERE: Final = (IN, copies_text.CUT)
_MEANT: Final = (COMMITTED, UNDER)


def _why_not(one: File) -> str:
    return copies_allowed.why_not(
        one.path, one.mode, one.where in _MEANT, one.how != NEW
    )


def _clean(one: Any) -> Any:
    if isinstance(one, str):
        return copies_allowed.safe(one)
    if isinstance(one, dict):
        its = cast(dict[str, Any], one)
        return {copies_allowed.safe(key): _clean(each) for key, each in its.items()}
    if isinstance(one, list | tuple):
        return [_clean(each) for each in cast(Sequence[Any], one)]
    return one


_NEW: Final = ".new"
_OLD: Final = ".old"
_FOLDERS: Final = ("files", "pieces", "lines", "old", "lists")
_DAY: Final = re.compile(r"\d{4}-\d\d-\d\d\.txt")


def _renewed(root: Path, before: Row) -> Row:
    try:
        state = _made_anew(root, before)
    except Exception:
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
    new, old = root / _NEW, root / _OLD
    if (new / _STATE).is_file():
        files.ensure_private_dir(old, base=root)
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
    clean: Row = _clean(was)
    place = _place(name)
    for part in ("pieces", "gone", "lines", "below", "old"):
        rows: dict[str, Row] = {}
        for key, its in was.get(part, {}).items():
            one: Row = _clean(its)
            if "project" in one:
                one["project"] = name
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
                lacks = {said: 1} | lacks if said else lacks
                store.put(f"{text}.txt", _text_again(raw, part, lacks))
        clean[part] = rows
    return clean


def _text_again(raw: bytes, part: str, lacks: copies_text.Lacks) -> bytes:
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
    return name.removeprefix("~/").strip("/") or "home"


LOST: Final = "Git lacks a part of it, so its files could not be read"


def _bytes(text: str) -> bytes:
    return text.encode(errors="surrogateescape")


def _sign(*parts: bytes) -> str:
    return hashlib.sha256(b"\0".join(parts)).hexdigest()


def _how(row: copies_pieces.Row) -> str:
    return GONE if not row.oid else CHANGED if row.before else NEW


class _Change(NamedTuple):
    file: File
    path: str
    was: str
    before: str


class _Job(NamedTuple):
    text: str
    said: str
    changes: list[_Change]


def _warn(store: _Store, one: Row, reason: str, *, earlier: float | None = None) -> Row:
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
        pending = self.store.pending = set[str]()
        try:
            found = self.run()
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
        text = f"old/{self.place}/{week}"
        states = [
            copies_text.Table(self._about_old(piece), found)
            for piece, found in self.weeks.get(week, ())
        ]
        now = {one.about["commit"] for one in states}
        was: Row = self.before.get("old", {}).get(week, {})
        raw = files.read_bytes(self.store.root / f"{text}.files")
        found = copies_text.tables(raw or b"")
        named = {one.about["commit"]: one for one in found if one.about.get("commit")}
        before = [one for commit, one in named.items() if commit not in now]
        states += before
        states.sort(key=lambda one: (-int(one.about.get("when", 0)), one.about["name"]))
        has = [one.about["commit"][:12] for one in states]
        lost = [one for one in was.get("commits", []) if one not in {*has}]
        cut = bool(was.get("cut"))
        if raw is not None and not copies_text.whole(found):
            nameless = len(named) < len(found) and now <= {*named} and not lost
            cut |= "commits" not in was or nameless
        if not states:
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

    def _open(
        self, at: Checkout | None
    ) -> tuple[list[File], list[_Change], int, float]:
        found: list[File] = []
        twice: list[File] = []
        changes: list[_Change] = []
        has, last = 0, 0.0
        if not at or not at.unchanged(self.work.repo):
            return [], [], 0, 0
        for one in sorted(at.files):
            file, size, when = self._loose(at, one)
            last = max(last, when)
            if file.state != OUT and has + size > self.settings.piece_mb * 1_000_000:
                file = file._replace(state=OUT, why=self._full(size))
            has += size if file.state != OUT else 0
            found.append(file)
            same = (file.mode, file.oid) == (one.was, one.before)
            if same and one.how == CHANGED and not one.mode:
                at.incomplete(_OTHER_NOW)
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
        out = File(OPEN, one.how, "", "", OUT, "", copies_allowed.safe(one.path))
        if one.stands is not None:
            why = copies_allowed.why_not(one.path, PART, False)
            return out._replace(mode=PART, oid=one.stands, why=why), 0, 0
        limit, known = self.settings.file_mb, bool(one.before)
        at = checkout.root
        if one.how == GONE:
            return _gone(OPEN, one.path), 0, _gone_since(at / one.path)
        directory = checkout.stamp.directory if checkout.stamp else ()
        raw = open_file.read(at, one.path, limit, known=known, directory=directory)
        if raw.why in (open_file.UNREAD, open_file.LINK_ON_THE_WAY) or (
            not raw.mode and one.how != copies_pieces.UNCHECKED
        ):
            checkout.incomplete(_OTHER_NOW)
        if one.how == copies_pieces.UNCHECKED:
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

    def _write(self) -> None:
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
    clean = copies_allowed.safe(path)
    if clean != path:
        return File(where, GONE, "", "", OUT, copies_allowed.SAID, clean)
    return File(where, GONE, "", "", "", "", path)


def _gone_since(path: Path) -> float:
    for at in path.parents:
        with suppress(OSError):
            return at.lstat().st_mtime
    return 0


def shown(at: Path) -> str:
    at = _from_home(at)
    parts = (
        "[private name removed]" if copies_pieces.private_part(part) else part
        for part in at.parts
    )
    clean = copies_allowed.safe(str(Path(*parts)))
    return clean if clean == str(at) else f"{clean} {_short(at)}"


def _from_home(at: Path) -> Path:
    with suppress(ValueError):
        return Path("~") / at.relative_to(Path.home())
    return at


def _short(at: Path) -> str:
    return _sign(os.fsencode(_from_home(at)))[:8]


def _again(name: str) -> str:
    at = _where(name)
    if at.is_dir() or not credential_text.NOTE.search(name):
        return shown(at)
    return f"{copies_allowed.safe(name[:-9])}{name[-9:]}"


def _where(name: str) -> Path:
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
    return seek(Path(at.anchor), Path(str(at)[:-9]).parts[1:]) or at


type Proofs = dict[Path, tuple[hidden_files.IndexStamp, hidden_files.IndexStamp]]


class _Places(NamedTuple):
    main: dict[str, Path]
    beside: list[str]
    titles: dict[str, str]
    skipped: dict[Path, str]
    checked: Proofs

    def current(self, name: str) -> bool:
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
    last = sorted(known, key=lambda one: (not one.parent, one.last))
    titles = {one.folder: one.title for one in last if one.folder}
    for child in skipped:
        main.pop(shown(child), None)
    return _Places(main, sorted(beside - main.keys()), titles, skipped, checked)


def _settings(main: Path) -> tuple[Settings, list[str], list[str]]:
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
    at: float
    lines: dict[str, str]
    silent: list[str]


ASK_S: Final = 40.0
_ASKED_AT_ONCE: Final = 8


def _asked(
    mains: Mapping[str, Path], lasting: Mapping[str, list[str]], mine: Collection[str]
) -> dict[str, _Answer]:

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
    settings, lasting, trouble = settings_
    was: Row = before.get("pieces", {})
    gone: Row = before.get("gone", {})
    lines: Row = before.get("below", {}) | before.get("lines", {})
    tips = {one["tip"] for one in (*was.values(), *gone.values()) if one["tip"]}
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
    root, began = _root(config, to), time.time()
    with files.exclusive_lock(root / _LOCK, timeout_s=0):
        _put_in_place(root)
        before = state_of(root)
        if not before:
            for part in _FOLDERS:
                _away(root / part)
        elif before["rule"] != RULE:
            before = _renewed(root, before)
        repos: dict[str, Row] = before.get("repos", {})
        now = {"form": FORM, "rule": RULE, "machine": platform.node()}
        store = _Store(root, before.get("seen", {}))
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
                chosen += [
                    one for one in its if one in new or one in ask_now.keys() & done
                ]
            except Exception as exc:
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
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        alone = getattr(ctypes.CDLL(None, use_errno=True), "syncfs", None)
        if alone is None:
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
