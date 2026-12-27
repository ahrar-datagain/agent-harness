"""Several sessions that open a store for the first time in the same moment wait for each other. And the one map of a program that all
of them share says after each commit what a new one would say, and nobody reads half of one."""

import json
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from tests.test_neighbours import Machine
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_readings import LEAD, TICKET, P, goes_out, told
from tests.test_readings import helper as helper

from harness_core import (
    context_pack,
    files,
    locks,
    migration_giver,
    migration_view,
    neighbours,
    packet,
    paths,
    radar,
    receipts,
    selection,
    shared_words,
    telemetry,
    threads,
    where,
    where_map,
    where_order,
    work,
)
from harness_core.leak.cache import ScanCache

type Opened = AbstractContextManager[Any]

ONE: dict[str, Callable[[paths.HarnessPaths, Path], Opened]] = {
    "context_pack": lambda c, at: context_pack._open_cache_db(c, at, write=True),  # pyright: ignore[reportPrivateUsage]
    "leak": lambda c, _: closing(ScanCache.open(c.state / "clean.sqlite3").connection),
    "locks": lambda c, at: locks.open_db(c, at, write=True),
    "migration_view": lambda c, _: migration_view.writing(c.state, c.state / "map"),
    "neighbours": lambda c, _: neighbours.writing(c.state),
    "radar": lambda c, at: radar.open_db(c, at, write=True),
    "receipts": lambda c, at: receipts.open_db(c, at, write=True),
    "selection": lambda _c, _: selection.store(write=True, create=True),
    "telemetry": lambda c, _: telemetry.open_db(c, write=True, timeout=5),
    "work": lambda c, at: work.open_db(c, at, write=True),
}
"""Every store that several sessions can open while it is new. The three others are made where nobody else looks."""

RACE = """
import multiprocessing, sys, threading
from pathlib import Path
from harness_core import locks, paths

config, many = paths.resolve(), int(sys.argv[1])
context = multiprocessing.get_context("fork")
together, refused = context.Barrier(3 * 3), context.SimpleQueue()

def one():
    for n in range(many):
        together.wait(30)
        try:
            with locks.open_db(config, Path(f"/new/{n}"), write=True):
                pass
        except Exception as error:
            refused.put(f"{n}: {error}")

def several():
    threads = [threading.Thread(target=one) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]

sessions = [context.Process(target=several) for _ in range(3)]
[s.start() for s in sessions]
[s.join() for s in sessions]
while not refused.empty():
    print(refused.get())
sys.exit(any(s.exitcode for s in sessions))
"""


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    found = paths.resolve()
    files.ensure_private_dir(found.state)
    return found


@contextmanager
def _new(at: Path, wait: float = 5) -> Generator[tuple[Any, Any]]:
    """A store that is not shared yet, with somebody who writes to it, and somebody who comes to it."""
    at.write_bytes(b"")
    with (
        closing(
            sqlite3.connect(at, isolation_level=None, check_same_thread=False)
        ) as writes,
        closing(sqlite3.connect(at, isolation_level=None, timeout=wait)) as comes,
    ):
        writes.execute("BEGIN IMMEDIATE")
        yield writes, comes


def _limit(db: Any) -> int:
    return db.execute("PRAGMA busy_timeout").fetchone()[0]


def test_the_keeper_gives_each_provider_one_turn_across_machines(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from harness_core import handed, limits_read

    clock = [int(time.time() // 60) * 60 + 59.9]
    monkeypatch.setattr(limits_read, "time", SimpleNamespace(time=lambda: clock[0]))
    ask = {"do": "limits", "providers": list(limits_read.PROVIDERS)}
    ready = threading.Barrier(10)

    def claim(_: int) -> list[str]:
        ready.wait(5)
        return handed.there(config, "", ask)["providers"]

    with ThreadPoolExecutor(max_workers=10) as pool:
        answers = list(pool.map(claim, range(10)))
    assert sorted(one for answer in answers for one in answer) == sorted(
        limits_read.PROVIDERS
    )
    assert not handed.there(config, "", ask)["providers"]
    clock[0] += 0.2
    assert not handed.there(config, "", ask)["providers"]
    clock[0] += 60
    assert handed.there(config, "", ask)["providers"] == list(limits_read.PROVIDERS)


def test_many_open_many_new_stores_at_once(config: paths.HarnessPaths) -> None:
    done = subprocess.run(
        [sys.executable, "-c", RACE, "60"], capture_output=True, text=True, timeout=60
    )
    assert (done.returncode, done.stdout) == (0, ""), done.stderr[-2000:]


@pytest.mark.parametrize("name", [*ONE][::4])
def test_each_store_waits_for_whoever_was_first(
    name: str, config: paths.HarnessPaths, tmp_path: Path
) -> None:
    with ONE[name](config, tmp_path):
        pass
    [at] = [p for p in config.state.rglob("*") if p.is_file() and _is_store(p)]
    with _new(at) as (first, _):
        ends = threading.Timer(0.2, first.execute, ["COMMIT"])
        begun = time.monotonic()
        ends.start()
        with ONE[name](config, tmp_path) as db:
            assert time.monotonic() - begun >= 0.2
            assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        ends.join()


def _is_store(at: Path) -> bool:
    return at.read_bytes()[:15] == b"SQLite format 3"


@pytest.mark.parametrize("wait", [0, 0.3])
def test_it_waits_no_longer_than_the_connection_does(
    tmp_path: Path, wait: float
) -> None:
    with _new(tmp_path / "new", wait) as (first, second):
        begun = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            files.share_sqlite(second)
        assert wait <= time.monotonic() - begun < wait + 2
        assert _limit(second) == wait * 1000
        first.execute("COMMIT")
        assert files.share_sqlite(second) == "wal"
        assert _limit(second) == wait * 1000


def test_whoever_asks_for_a_number_waits_and_a_turn_does_not(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    ledger = locks.db_path(config, tmp_path)
    with locks.open_db(config, tmp_path, write=True) as db:
        db.execute("INSERT INTO numbers VALUES('f', '1')")
    with closing(
        sqlite3.connect(ledger, isolation_level=None, check_same_thread=False)
    ) as alone:
        # As in the moment in which a list becomes shared, only longer.
        alone.execute("PRAGMA journal_mode=DELETE")
        alone.execute("BEGIN EXCLUSIVE")
        begun = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            migration_view.numbers(ledger)
        assert time.monotonic() - begun < 1
        ends = threading.Timer(0.5, alone.execute, ["COMMIT"])
        ends.start()
        known = migration_giver._here(config, tmp_path)  # pyright: ignore[reportPrivateUsage]
        assert known == {"f": ["1"]}
        ends.join()


def test_what_waiting_does_not_cure_is_said_at_once(tmp_path: Path) -> None:
    at = tmp_path / "store"
    with closing(sqlite3.connect(at)) as db:
        db.execute("CREATE TABLE a(b)")
    begun = time.monotonic()
    with closing(sqlite3.connect(f"{at.as_uri()}?mode=ro", uri=True)) as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            files.share_sqlite(db)
        assert _limit(db) == 5000
    at.write_bytes(b"no store at all" * 99)
    with (
        closing(sqlite3.connect(at)) as db,
        pytest.raises(sqlite3.DatabaseError, match="not a database"),
    ):
        files.share_sqlite(db)
    assert time.monotonic() - begun < 4


def test_every_store_is_shared_in_this_one_way() -> None:
    top = Path(files.__file__).parents[3]
    found = [
        path.name
        for path in top.glob("*/src/**/*.py")
        if "journal_mode=wal" in path.read_text().lower()
    ]
    assert found == ["files.py"]


BEFORE = {
    "app/prices.py": '"""What things cost."""\n\ndef price(thing):\n    return tax(thing) + 1\n\n\ndef old(thing):\n    return thing\n',
    "app/taxes.py": "from app import prices\n\n\ndef tax(thing):\n    return 19 if thing else prices.price(None)\n",
    "app/gone.py": "from app.taxes import tax\n\n\ndef gone():\n    return tax(1)\n",
    "web/shop.ts": 'import { basket } from "./basket";\n\nexport function shop() {\n  return basket();\n}\n',
    "web/basket.ts": "export function basket() {\n  return 1;\n}\n",
}
AFTER = {
    "app/prices.py": '"""What things cost now."""\n\ndef price(thing):\n    return tax(thing) + rebate(thing)\n\n\ndef rebate(thing):\n    return 0\n',
    "web/basket.ts": "export function basket() {\n  return rebate();\n}\n",
    "app/new/bills.py": "from app import prices\n\n\nclass Bill:\n    def pay(self):\n        return prices.rebate(self)\n",
}


def _all(db: sqlite3.Connection) -> dict[str, list[Any]]:
    """All that a map says, without the numbers that things have in it."""
    of = "JOIN places p ON p.id = {} JOIN files f ON f.id = p.file"
    ask = {
        "files": "SELECT f.path, n.name, f.lines, f.says FROM files f JOIN names n ON n.id = f.module",
        "places": "SELECT f.path, p.name, n.name, p.a, p.b, p.doc FROM places p JOIN files f ON f.id = p.file JOIN names n ON n.id = p.last",
        "uses": f"SELECT n.name, f.path, p.name FROM uses u JOIN names n ON n.id = u.name {of.format('u.place')}",
        "brings": "SELECT f.path, n.name, o.name FROM brings b JOIN files f ON f.id = b.file JOIN names n ON n.id = b.name LEFT JOIN names o ON o.id = b.of WHERE b.of",
        "through": f"SELECT f.path, p.name, n.name, o.name FROM through t JOIN names n ON n.id = t.name JOIN names o ON o.id = t.of {of.format('t.place')}",
        "names": "SELECT name FROM names WHERE defined + used > 0",
        "counted wrong": "SELECT name FROM names n WHERE defined <> (SELECT count(*) FROM places WHERE last = n.id) OR used <> (SELECT count(*) FROM uses WHERE name = n.id)",
        "words": f"SELECT f.path, p.name FROM words w {of.format('w.rowid')} WHERE words MATCH 'price OR rebate OR basket OR gone OR old'",
    }
    return {what: sorted(db.execute(sql).fetchall()) for what, sql in ask.items()}


def _program(repo: Path, some: dict[str, str]) -> None:
    for path, text in some.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)


def _commit(repo: Path) -> str:
    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    if not (repo / ".git").exists():
        git("init", "-q", "-b", "main")
    git("add", "--", "app", "web")
    git("-c", "user.name=a", "-c", "user.email=a@b.c", "commit", "-q", "-m", "x")
    return git("rev-parse", "HEAD")


def test_a_map_that_went_on_says_what_a_new_one_says(tmp_path: Path) -> None:
    repo = tmp_path / "shop"
    _program(repo, BEFORE)
    first = _commit(repo)
    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as goes_on,
        closing(sqlite3.connect(":memory:", isolation_level=None)) as open_files,
        closing(sqlite3.connect(":memory:", isolation_level=None)) as new,
    ):
        for db in (goes_on, open_files):
            where_map.make(db, repo, first)
        assert not where_map.worn(goes_on)
        _program(repo, AFTER)
        (repo / "app/gone.py").unlink()
        where_map.make(goes_on, repo, _commit(repo))
        where_map.make(new, repo, "HEAD")
        changes = [(path, "", text) for path, text in AFTER.items()]
        where_map.replace(open_files, [*AFTER, "app/gone.py"], changes)
        said = _all(new)
        assert _all(goes_on) == said == _all(open_files)
        assert ("app/new/bills.py", "Bill.pay") in said["words"]
        assert ("app/new/bills.py", "Bill.pay", "rebate", "prices") in said["through"]
        assert not said["counted wrong"]
        # SQLite weighs words by all places there ever were. So a map doesn't go on forever.
        assert where_map.worn(goes_on)
        assert not where_map.worn(new)


def test_nobody_reads_half_a_map(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, folder = tmp_path / "shop", config.cache / "where" / "shop"
    files.ensure_private_dir(folder, base=config.cache)
    _program(repo, BEFORE)
    first = _commit(repo)
    whole = where_map.make

    def half(db: sqlite3.Connection, repo: Path, commit: str) -> None:
        whole(db, repo, commit)
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(where_map, "make", half)
    where.make(str(repo), str(folder), first)
    assert not [*folder.glob("*.db"), *folder.glob("*.tmp*")]
    assert (folder / "why").read_text() == "OperationalError"
    monkeypatch.setattr(where_map, "make", whole)
    where.make(str(repo), str(folder), first)
    assert [one.name for one in folder.iterdir() if one.suffix in {".db", ".tmp"}] == [f"{first}.{where_map.FORM}.db"]  # fmt: skip
    assert not (folder / "why").exists()


def test_nobodys_open_files_get_into_the_map_of_all(tmp_path: Path) -> None:
    repo, at = tmp_path / "shop", tmp_path / "shop.db"
    _program(repo, BEFORE)
    first = _commit(repo)
    with closing(sqlite3.connect(at, isolation_level=None)) as db:
        where_map.make(db, repo, first)
    was = at.read_bytes()
    with closing(where._own_layer(at)) as mine, closing(where._own_layer(at)) as other:  # pyright: ignore[reportPrivateUsage]
        where_map.replace(mine, ["app/gone.py"], [("app/mine.py", "", "def mine():\n    return 1\n")])  # fmt: skip
        ask = "SELECT count(*) FROM places WHERE name = 'mine'"
        assert (mine.execute(ask).fetchone(), other.execute(ask).fetchone()) == ((1,), (0,))  # fmt: skip
        for word in ("COMMIT", "END", "ROLLBACK"):
            with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                mine.execute(word)
    assert at.read_bytes() == was
    assert [one.name for one in tmp_path.iterdir() if one.name.startswith(at.name)] == [at.name]  # fmt: skip


def test_whoever_is_to_change_something_gets_the_places_for_their_own_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    """A wrong answer here says nothing: a reader would pay for places that nobody needs, a helper would do without theirs, or get
    those of the piece before."""
    begins = '[T3 Code: the agent in T3 thread "a" sent this message, not the user.]\n\n'  # fmt: skip
    asked, own = list[Any](), True

    def places(*of: Any) -> str:
        asked.append(of)
        return "places"

    def got_a_folder(_: str) -> bool:
        return own

    monkeypatch.setattr(where, "places", places)
    monkeypatch.setattr(threads, "got_a_folder", got_a_folder)

    def gets(title: str, text: str, first: str = "", **more: Any) -> list[str]:
        asked.clear()
        its = threads.Came(title=title, text=text, first="1", first_text=first or text)

        def came(*_: str) -> threads.Came:
            return its

        monkeypatch.setattr(threads, "came", came)
        said = where_order.said({"prompt": begins + text, "cwd": str(tmp_path), **more}, "me")  # fmt: skip
        assert bool(said) == bool(asked) and all(of[0] == tmp_path for of in asked)
        return asked[0][1] if asked else []

    order = "Bills that were paid twice are shown in red. " * 200
    title = "PAID TWICE · shown in red"
    assert gets(title, order) == [title, f"{title}\n{order[: where_order.FIRST]}"]
    # A document that a short order names adds a wording, and the order's own words stay.
    (tmp_path / "ORDER.md").write_text(order)
    short = f"Mend `reader.py`. Rules: `/not/here.md`, `{tmp_path}/ORDER.md`."
    assert gets(title, short) == [title, f"{title}\n{short}", gets(title, order)[1]]
    # A new piece in the same thread, with the packet around it: the title and the packet speak of the one before.
    piece = "Your next piece: **the export has a column for the day.** It stands beside the amount."
    whole = f"{packet.first_line('me')}\n\n{piece}\n\n---\n\n## The piece before\nPAID TWICE"
    name = piece.partition(": ")[2]
    assert gets(title, whole, order) == [name, f"{name}\n{piece}"]
    assert not gets(title, "Thank you, that is right. Go on.", order)
    assert not gets("REVIEW · the reader of PAID TWICE", order)
    assert not gets(title, f"Read-only. {order}")
    own = False
    assert not gets(title, order)
    assert not gets(title, order, workspacePaths=[str(tmp_path)], invocationNum=1, lastUserInput=begins + order)  # fmt: skip


def test_no_order_and_no_word_of_a_person_is_lost_in_what_stands_around_them(helper: Machine, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    """A message that didn't arrive is kept and sent again as it was written, whatever lines of ours it has in it. A repair has the order of
    its own piece, however much was said since."""
    order = f"Your next unit: {TICKET}.\n\n---\n\n## Your order for this piece\n\nDon't change what is posted.\n\n---\n\nNot shown here. It stays."
    told(helper, order, LEAD)
    finds = "The reader finds:\nHIGH a.py:1 · wrong."
    found = goes_out(helper, finds)["message"].partition("\n\n")[2]
    # Another machine that isn't updated yet looks for the first heading, and it sends once more what it takes for something else.
    assert order in found
    for before in packet._PACKETS:  # pyright: ignore[reportPrivateUsage]
        assert before.split(found, maxsplit=1)[0] == finds
    # What such a machine has built has no length, and the order of the piece can come first in it.
    built = f"{packet.first_line('mcp:helper')}\n\n{finds}\n\n---\n\n## Your order for this piece (X)\n{order}\n\n## The checkout\nclean"
    assert packet.order_of(built) == finds
    many = f"""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 250) INSERT INTO {P}messages
               SELECT 'later' || i, 'mcp:helper', 'user', ?1, ?2, ?1 FROM n"""
    helper.sql(many, packet._iso(time.time() - 700), json.dumps(LEAD | {"text": "Thanks."}))  # pyright: ignore[reportPrivateUsage]  # fmt: skip
    assert order in goes_out(helper, finds)["message"]
    said = goes_out(helper, order)["message"]
    # With a whole packet in the middle, and with the body of one and more behind it.
    quotes = f"{order}\n\nSo it went out:\n\n{said}"
    goes_on = f"{said.partition('\n\n')[2]}\n\nAnd leave the old ones alone."
    for text in (order, quotes, goes_on):
        assert packet.order_of(goes_out(helper, text)["message"]) == text

    def typed(*_: object, **__: object) -> shared_words.Found:
        row = shared_words.Row(packet._iso(time.time()), "", "", "", f"Ship {TICKET} today.", "")  # pyright: ignore[reportPrivateUsage]  # fmt: skip
        return shared_words.Found([("", row)], [])

    monkeypatch.setattr(shared_words, "everywhere", typed)
    line = {"asked": f"Do not ship {TICKET} today"}
    said = packet._person(helper.config, None, TICKET, line, packet._Left())  # pyright: ignore[reportPrivateUsage]  # fmt: skip
    assert "Do not ship" in said and ": Ship" in said
