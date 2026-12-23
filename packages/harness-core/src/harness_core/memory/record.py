"""Which notes of a store are retired. A small file says so, and no note is ever moved, changed or deleted for it.

A row says of one note and of what it said at that moment (its digest) that it is retired, and why. So a note that somebody
saves again is current again by itself: it is not what the row speaks of. Rows are only added. What counts for a note is
the last row about it, and going back is one more row.

A note that takes over from another one is written after the row that says so. The row names the new note and its digest,
and counts only once that file is there with that content. Until then the old note is current. A command that is stopped at
any point leaves one of the two current, never none.

The rows are in two files, in the harness's state and in its configuration. They are read together, and a row in one of
them counts. A mark in the folder of notes says that there were rows. If both files are gone while it stands, nobody can
say what was retired: that is said with every answer (`Record.lost`), and nothing is retired until a person starts anew.
"""

import contextlib
import json
import os
import secrets
from collections.abc import Generator, Iterable, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Final, cast

from harness_core import files, paths
from harness_core.clock import SYSTEM, Clock, read_ns, utc_stamp
from harness_core.errors import HarnessError
from harness_core.memory import folders, stores

FORMAT: Final = 1
MARK: Final = "retired"
_MARK_TEXT: Final = (
    b"Some notes in this folder are retired: they are kept, and no longer given as current.\n"
    b"`harness memory find --archived WORDS` finds them. Without this file nobody notices when the list is lost.\n"
)
_WHOLE: Final = 1 << 30
_OPS: Final = frozenset({"retired", "undone", "settled", "abandoned", "anew"})
REPLACED: Final = "replaced"

type Version = tuple[str, str]
"""A note by its path inside the store, and the digest of what it said."""


@dataclass(frozen=True)
class Row:
    op: str
    """``retired`` and ``undone`` are about a note. ``settled``: the note that takes over in this run is there.
    ``abandoned``: it never came. ``anew``: a person said that what was retired before is not known."""
    run: str = ""
    note: str = ""
    sha: str = ""
    why: str = ""
    """``status``, ``labelled``, ``named`` (a person or agent named it) or ``replaced``."""
    by: str = ""
    """The note that takes over, by its path, and its digest."""
    by_sha: str = ""
    at: int = 0
    n: int = 0

    @property
    def version(self) -> Version:
        return self.note, self.sha


@dataclass(frozen=True)
class Record:
    rows: tuple[Row, ...] = ()
    lost: bool = False
    """There were rows, and both files that held them are gone or damaged."""
    one_copy: bool = False
    """One of the two files is gone or damaged. The next row written makes it whole."""
    waiting: tuple[Row, ...] = ()
    """Replacements whose new note was not seen to arrive: `retired` does not have them."""
    arrived: frozenset[str] = frozenset()
    """Runs whose new note is there although no row says so yet."""
    ruling: dict[Version, Row] = field(default_factory=dict[Version, Row])
    """The last row about each version of a note."""

    @property
    def retired(self) -> dict[Version, Row]:
        return {
            version: row for version, row in self.ruling.items() if self.counts(row)
        }

    def counts(self, row: Row) -> bool:
        """Whether this row is why a note is retired now."""
        return (
            row.op == "retired"
            and self.ruling.get(row.version) is row
            and (row not in self.waiting or row.run in self.arrived)
        )


def _copies(config: paths.HarnessPaths, store: stores.Store) -> tuple[Path, Path]:
    return (
        config.config / "memory" / f"{store.id}.json",
        config.memory_dir / "stores" / store.id / "retired.json",
    )


def _read_copy(path: Path) -> list[Row] | None:
    """The rows of one file, or ``None`` when it is not there. A damaged one raises ``ValueError``. One that a newer build
    wrote is refused: what it says is not known here, and nothing may be written over it."""
    try:
        value = files.read_state(path, default=False)
    except HarnessError:
        raise ValueError from None
    if value is False:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("rows"), list):
        raise ValueError
    rows: list[Row] = []
    kinds = {f.name: f.type for f in fields(Row)}
    newer = value.get("format") != FORMAT
    for item in cast(list[object], value["rows"]):
        if not isinstance(item, dict):
            raise ValueError
        row = cast(dict[str, object], item)
        newer = newer or row.get("op") not in _OPS or not row.keys() <= kinds.keys()
        if newer:
            raise HarnessError("memory_record_newer", paths=[path])
        if any(type(row[key]) is not kinds[key] for key in row):
            raise ValueError
        rows.append(Row(**cast(dict[str, str], row)))  # pyright: ignore[reportArgumentType]
    return rows


def _fold(rows: Iterable[Row]) -> tuple[dict[Version, Row], list[Row]]:
    """The last row about each version, and the replacements that nothing settled."""
    closed: dict[str, str] = {}
    listed = list(rows)
    for row in listed:
        if row.op in ("settled", "abandoned"):
            closed[row.run] = row.op
    ruling: dict[Version, Row] = {}
    for row in listed:
        if row.note and closed.get(row.run) != "abandoned":
            ruling[row.version] = row
    waiting = [
        row
        for row in ruling.values()
        if row.op == "retired" and row.why == REPLACED and row.run not in closed
    ]
    return ruling, waiting


def load(config: paths.HarnessPaths, store: stores.Store) -> Record:
    """What is known of a store that is there. Two small files, whatever the number of notes."""
    found: list[list[Row] | None] = []
    for path in _copies(config, store):
        try:
            found.append(_read_copy(path))
        except ValueError:
            found.append(None)
    good = [rows for rows in found if rows is not None]
    with folders.opened(store) as top:
        if not good:
            damaged = any(os.path.lexists(p) for p in _copies(config, store))
            return Record(lost=damaged or _marked(top))
        # Each file is written whole from both, so one of them holds the other, unless somebody put an older one back.
        rows = sorted(
            {row for rows in good for row in rows}, key=lambda row: (row.n, row.at)
        )
        ruling, waiting = _fold(rows)
        arrived: set[str] = set()
        for row in waiting:
            file = folders.read(top, row.by, most=_WHOLE)
            if file is not None and file.sha == row.by_sha:
                arrived.add(row.run)
    return Record(
        tuple(rows),
        one_copy=len(good) == 1 and bool(rows),
        waiting=tuple(waiting),
        arrived=frozenset(arrived),
        ruling=ruling,
    )


def _marked(top: int) -> bool:
    try:
        return folders.read(top, f"{folders.AREA}/{MARK}", most=_WHOLE) is not None
    except PermissionError:
        return True


def run_name(clock: Clock = SYSTEM) -> str:
    stamp = utc_stamp(read_ns(clock=clock)).replace("-", "").replace(":", "")
    return f"run-{stamp}-{secrets.token_hex(4)}"


class Writer:
    """Adds rows, for whoever holds the store's lock."""

    def __init__(
        self, config: paths.HarnessPaths, store: stores.Store, clock: Clock
    ) -> None:
        self._config = config
        self.store = store
        self._clock = clock
        self.record = load(config, store)
        self.half: str = ""
        """One of the two files could not be written, by this error code. The rows count all the same."""

    def needs_record(self) -> None:
        if self.record.lost:
            raise HarnessError("memory_record_lost")

    def start_anew(self) -> None:
        self._write([Row("anew")])

    def add(self, rows: Sequence[Row]) -> None:
        """Nothing counts as done before both files are on disk, or one of them and the other one is named."""
        self.needs_record()
        if not rows:
            return
        # Nobody else is replacing a note now: what still waits has arrived or never will.
        waited = dict.fromkeys(row.run for row in self.record.waiting)
        closing = [
            Row("settled" if run in self.record.arrived else "abandoned", run)
            for run in waited
        ]
        self._write([*closing, *rows])

    def close(self, run: str, op: str) -> None:
        """Say what became of the new note of a run that replaced another one: ``settled`` or ``abandoned``."""
        self._write([Row(op, run)])

    def _write(self, rows: Sequence[Row]) -> None:
        at = read_ns(clock=self._clock) // 1_000_000_000
        last = max((row.n for row in self.record.rows), default=0)
        new = [
            replace(row, at=at, n=last + number) for number, row in enumerate(rows, 1)
        ]
        document = {
            "format": FORMAT,
            "rows": [asdict(row) for row in (*self.record.rows, *new)],
        }
        data = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode()
        with folders.opened(self.store) as top, folders.corner(top) as corner:
            with contextlib.suppress(FileExistsError):
                mark = os.open(
                    MARK,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    files.FILE_MODE,
                    dir_fd=corner,
                )
                try:
                    files.write_all(mark, _MARK_TEXT)
                finally:
                    os.close(mark)
        second, first = _copies(self._config, self.store)
        self._config.ensure_config_dir(second.parent)
        _publish(second, data)
        try:
            stores.state_dir(self._config, self.store)
            _publish(first, data)
        except HarnessError as exc:
            self.half = exc.code
        self.record = load(self._config, self.store)


def _publish(path: Path, data: bytes) -> None:
    """Put the rows in place. A damaged file is not written over: it stays beside, for whoever wants to look."""
    try:
        _read_copy(path)
    except ValueError:
        os.rename(path, path.with_name(f"{path.name}.damaged-{secrets.token_hex(4)}"))
    files.atomic_write(path, data)


@contextlib.contextmanager
def writing(
    config: paths.HarnessPaths, store: stores.Store, *, clock: Clock = SYSTEM
) -> Generator[Writer]:
    """Hold the store's lock. Whatever writes for a store looks, decides and writes inside it."""
    stores.usable(store)
    with files.exclusive_lock(stores.state_dir(config, store) / stores.LOCK):
        yield Writer(config, store, clock)
