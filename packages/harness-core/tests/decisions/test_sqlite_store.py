"""Storage checks through the public decision store."""

import datetime as dt
import os
import select
import signal
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from harness_core import clock, leak, paths
from harness_core.decisions import DecisionStore as Store
from harness_core.errors import HarnessError

from .test_store import ACME, ORIGIN, TENANT, claim, event


def stream(root: Path) -> Store:
    return Store(
        paths.resolve({"HOME": str(root)}),
        TENANT,
        ACME,
        denylist=leak.Denylist.parse(""),
        clock=clock.ManualClock(0),
        tz=dt.UTC,
    )


def test_one_history(tmp_path: Path) -> None:
    s = stream(tmp_path)
    a = s.append(event(), expected_revision=0)
    assert a.version.position == 1 and s.check_current(a.version).status == "current"
    assert (s.root / "history").is_file()
    with closing(sqlite3.connect(s.root / "history")) as db:
        assert {
            k
            for (k,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        } == {"meta", "ev", "edge"}
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_unsupported_runtime_has_no_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = stream(tmp_path)
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 51, 2))
    with pytest.raises(HarnessError, match=r"SQLite 3\.51\.3"):
        s.append(event(), expected_revision=0)
    assert not s.root.exists()


def test_unknown_directory(tmp_path: Path) -> None:
    s = stream(tmp_path)
    s.root.mkdir(parents=True, mode=0o700)
    extra = s.root / "unknown"
    extra.write_bytes(b"unknown")
    assert s.read(event().ref).status == "gap"
    with pytest.raises(HarnessError):
        s.append(event(), expected_revision=0)
    assert extra.read_bytes() == b"unknown" and not (s.root / "history").exists()


def test_corrupt_payload_is_local_and_can_be_closed(tmp_path: Path) -> None:
    s = stream(tmp_path)
    root = s.append(event(), expected_revision=0).version
    child = s.append(event("child", body=claim(root)), expected_revision=0).version
    other = s.append(event("other"), expected_revision=0).version
    with closing(sqlite3.connect(s.root / "history", autocommit=True)) as db:
        db.execute("UPDATE ev SET body=x'FF' WHERE p=1")
    a, b, c = s.check_many((root, child, other))
    assert a.status == b.status == "gap" and c.status == "current"
    assert a.version == root and a.sequence == 1
    with pytest.raises(HarnessError, match="decision_gap"):
        s.append(event(), expected_revision=0)
    with pytest.raises(HarnessError, match="decision_gap"):
        s.append(event(sequence=3, generation=2), expected_revision=1)
    gone = s.invalidate(
        root.ref,
        "revoked",
        expected_revision=1,
        sequence=2,
        event_id="d" * 32,
        provenance=ORIGIN,
    )
    assert s.check_current(root).version == gone.version
    assert s.check_current(root).invalidation == "revoked"
    fresh = s.append(event(sequence=3, generation=2), expected_revision=2)
    assert s.check_current(fresh.version).status == "current"
    assert s.check_current(child).status != "current"
    assert s.append(event("later"), expected_revision=0).version.position == 6


def test_missing_pin_is_never_hidden_by_a_second_requested_root(tmp_path: Path) -> None:
    s = stream(tmp_path)
    root = s.append(event(), expected_revision=0).version
    child = s.append(
        event("child", body=claim(root, root)), expected_revision=0
    ).version
    assert s.check_current(child).status == "current"
    with closing(sqlite3.connect(s.root / "history", autocommit=True)) as db:
        db.execute("DELETE FROM edge WHERE ordinal=0")
    assert [v.status for v in s.check_many((child, root))] == ["gap", "current"]


@pytest.mark.parametrize(
    "damage", ["missing", "foreign", "mode", "link", "tip", "chain", "sidecar"]
)
def test_lost_or_unsafe_history_is_never_reinitialized(
    tmp_path: Path, damage: str
) -> None:
    s = stream(tmp_path)
    v = s.append(event(), expected_revision=0).version
    p = s.root / "history"
    if damage == "missing":
        p.unlink()
    elif damage == "mode":
        p.chmod(0o644)
    elif damage == "link":
        (tmp_path / "other").hardlink_to(p)
    elif damage == "sidecar":
        (s.root / "history-wal").symlink_to(tmp_path / "absent")
    else:
        with closing(sqlite3.connect(p, autocommit=True)) as db:
            db.execute(
                {
                    "foreign": "UPDATE meta SET stream='other'",
                    "tip": "UPDATE meta SET hi=0",
                    "chain": "UPDATE ev SET prev='broken'",
                }[damage]
            )
    assert s.check_current(v).status == "gap"
    with pytest.raises(HarnessError):
        s.append(event(sequence=2, generation=2), expected_revision=1)
    assert p.exists() == (damage != "missing")


def test_no_scan_on_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = stream(tmp_path)
    a = s.append(event(), expected_revision=0)

    def broken(*args: object) -> None:
        raise ValueError

    monkeypatch.setattr(leak, "scan_fields", broken)
    assert s.check_current(a.version).status == "current"
    with pytest.raises(HarnessError, match="decision_private"):
        s.append(event("other"), expected_revision=0)


def test_same_revision_concurrently(tmp_path: Path) -> None:
    s = stream(tmp_path)
    a = s.append(event(), expected_revision=0)

    def attempt(n: int) -> str:
        try:
            s.append(event(sequence=n + 2, generation=2), expected_revision=1)
            return "published"
        except HarnessError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(attempt, range(10)))
    assert results.count("published") == 1 and results.count("decision_conflict") == 9
    assert s.check_current(a.version).invalidation == "superseded"


# Run a second interpreter with its own SQLite library and model generation.
# Kill it at a precisely reported boundary rather than racing a timer.
WORKER = """
import sys,sqlite3
from pathlib import Path
from harness_core.decisions import model, history
from test_store import event,claim,store
s=store(Path(sys.argv[1]))
mode=sys.argv[2]
v=s.read(event().ref).version
if mode.startswith("bootstrap-"):
    from harness_core.decisions import database
    real=database.sync
    def pause(path,*,directory=False):
        real(path,directory=directory)
        cut=mode.removeprefix("bootstrap-")
        if path.name==cut or (cut=="history" and path==s.root and (s.root/cut).exists()):
            print("paused",flush=True)
            input()
    database.sync=pause
    s.append(event(),expected_revision=0)
elif mode=='generation':
    model.MEANING+=1
    history.BUILD='b'*64
    schema=model.SCHEMA
    model.SCHEMA+='-future'
    newer=s.append(event('future'),expected_revision=0)
    model.SCHEMA=schema
    print('published',flush=True)
    assert input()=='continue'
    assert s.check_current(newer.version).invalidation=='revoked'
    assert s.append(event('future'),expected_revision=0).replayed
    assert s.check_current(v).status=='current'
    print('confirmed',flush=True)
else:
    connect=sqlite3.connect
    class Paused(sqlite3.Connection):
        def execute(self,sql,*args):
            result=super().execute(sql,*args)
            if sql.startswith(mode):
                print('paused',flush=True)
                input()
            return result
    sqlite3.connect=lambda *a,**kw:connect(*a,**kw,factory=Paused)
    s.append(event('child',body=claim(v)),expected_revision=0)
"""


@contextmanager
def worker(root: Path, mode: str) -> Generator[subprocess.Popen[bytes]]:
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", WORKER, str(root), mode],
        cwd=Path(__file__).parent,
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    with child:
        try:
            assert child.stdout and select.select([child.stdout], [], [], 20)[0]
            assert child.stdout.readline() == (
                b"published\n" if mode == "generation" else b"paused\n"
            )
            yield child
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=10)


@pytest.mark.parametrize(
    "statement",
    ["BEGIN IMMEDIATE", "INSERT INTO ev", "INSERT INTO edge", "UPDATE meta", "COMMIT"],
)
def test_process_death(tmp_path: Path, statement: str) -> None:
    s = stream(tmp_path)
    v = s.append(event(), expected_revision=0).version
    candidate = event("child", body=claim(v))
    committed = statement == "COMMIT"
    with worker(tmp_path, statement):
        assert s.check_current(v, timeout_s=0).status == "current"
        assert s.read(candidate.ref).status == ("current" if committed else "missing")
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in s.root.iterdir())
    reopened = stream(tmp_path)
    # Both readers must see the same committed prefix without application repair.
    with ThreadPoolExecutor(2) as pool:
        views = list(pool.map(reopened.read, (candidate.ref, candidate.ref)))
    assert views[0] == views[1] and views[0].status == (
        "current" if committed else "missing"
    )
    retry = replace(candidate, event_id="e" * 32) if committed else candidate
    result = reopened.append(retry, expected_revision=0)
    assert result.version.event_id == candidate.event_id
    assert result.replayed == committed and result.version.position == 2
    assert reopened.check_current(result.version).status == "current"


def test_overlapping_generations(tmp_path: Path) -> None:
    s = stream(tmp_path)
    v = s.append(event(), expected_revision=0).version
    with worker(tmp_path, "generation") as child:
        future = s.read(event("future").ref)
        assert future.status == "gap" and future.version is not None
        assert s.check_current(v).status == "current"
        s.append(event("ordinary"), expected_revision=0)
        s.invalidate(
            future.version.ref,
            "revoked",
            expected_revision=1,
            sequence=2,
            event_id="c" * 32,
            provenance=ORIGIN,
        )
        out, _ = child.communicate(b"continue\n", timeout=20)
        assert out == b"confirmed\n" and child.returncode == 0
    assert s.read(event("future").ref).status == "invalidated"


def test_engine_length_limit_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_store import SCOPE, digest

    s = stream(tmp_path)
    v = s.append(event(), expected_revision=0).version
    original = sqlite3.connect

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = original(*args, **kwargs)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8192)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    large = event(
        "wide", body=replace(SCOPE, targets=tuple(digest(str(i)) for i in range(150)))
    )
    with pytest.raises(HarnessError, match="too large") as exc:
        s.append(large, expected_revision=0)
    assert large.event_id not in str(exc.value)
    assert s.check_current(v).status == "current"
    assert s.read(large.ref).status == "missing"
    assert s.append(event("small"), expected_revision=0).version.position == 2


def test_indexed_single_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.decisions import history
    from harness_core.decisions.storage import ZERO

    s = stream(tmp_path)
    v = s.append(event(), expected_revision=0).version
    with closing(sqlite3.connect(s.root / "history")) as db:
        plans = [
            r[-1]
            for r in db.execute(
                "EXPLAIN QUERY PLAN " + history.SNAPSHOT,
                {"zero": ZERO, "stream": s.root.name, "families": "[]"},
            )
        ]
        assert not any(
            plan.startswith(("SCAN ev", "SCAN edge", "SCAN x ", "SCAN e "))
            for plan in plans
        )
        assert any("SEARCH e USING PRIMARY KEY" in p for p in plans)
        assert any("SEARCH ev USING COVERING INDEX" in p for p in plans)
    original = sqlite3.connect
    calls: list[str] = []

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = original(*args, **kwargs)
        db.set_trace_callback(calls.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    for count in (1, 1000):
        batch = (v, *(replace(v, ref=event(str(i)).ref) for i in range(1, count)))
        calls.clear()
        views = s.check_many(batch)
        assert len(views) == count and views[0].status == "current"
        assert all(r.status == "missing" for r in views[1:])
        assert len([p for p in calls if not p.startswith("PRAGMA")]) == 1


@pytest.mark.parametrize("cut", ["initial", "history", "initialized"])
def test_restart_interrupted_first_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    from harness_core.decisions import database
    from harness_core.decisions.storage import sync as real

    s = stream(tmp_path)

    def interrupt(path: Path, *, directory: bool = False) -> None:
        real(path, directory=directory)
        if path.name == cut or (
            cut == "history" and path == s.root and (s.root / cut).exists()
        ):
            raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(database, "sync", interrupt)
        with pytest.raises(HarnessError, match="decision_gap"):
            s.append(event(), expected_revision=0)
    assert stream(tmp_path).append(event(), expected_revision=0).version.position == 1


def test_new_reader_rechecks_old_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.decisions import contract, model

    from .test_store import SCOPE

    s = stream(tmp_path)
    # The earlier writer records both its own root and its delegation.
    # An older reader cannot use a root written under a newer meaning.
    with monkeypatch.context() as old:
        old.setattr(model, "MEANING", model.MEANING - 1)
        root = s.append(event(), expected_revision=0).version
    unsafe = event(
        "old",
        body=replace(SCOPE, parent=root),
        origin=replace(ORIGIN, source="delegation", role="writer"),
    )
    with pytest.raises(HarnessError, match="decision_authority"):
        s.append(unsafe, expected_revision=0)
    with monkeypatch.context() as old:
        old.setattr(model, "MEANING", model.MEANING - 1)

        def legacy_rule(*args: object) -> None:
            pass

        old.setattr(contract, "check_authority", legacy_rule)
        bad = s.append(unsafe, expected_revision=0).version
        child = s.append(event("claim", body=claim(bad)), expected_revision=0).version
    assert [v.status for v in s.check_many((root, bad, child))] == [
        "current",
        "gap",
        "gap",
    ]
    assert s.append(event("other"), expected_revision=0).version.position == 4
    assert [(p.position, p.reason, p.dependents) for p in s.verify().problems] == [
        (2, "decision_authority", 1)
    ]


def test_grandparent_withdrawn_between_snapshot_and_begin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.decisions import database

    s = stream(tmp_path)
    root = s.append(event(), expected_revision=0).version
    child = s.append(event("child", body=claim(root)), expected_revision=0).version
    grandchild = event("grandchild", body=claim(child))
    transaction = database.transaction

    @contextmanager
    def race(db: sqlite3.Connection, path: Path) -> Generator[None]:
        assert not db.in_transaction
        monkeypatch.setattr(database, "transaction", transaction)
        stream(tmp_path).invalidate(
            root.ref,
            "revoked",
            expected_revision=1,
            sequence=2,
            event_id="d" * 32,
            provenance=ORIGIN,
        )
        with transaction(db, path):
            yield

    monkeypatch.setattr(database, "transaction", race)
    with pytest.raises(HarnessError, match="decision_conflict"):
        s.append(grandchild, expected_revision=0)
    assert s.check_current(child).status == "invalidated"
    assert s.read(grandchild.ref).status == "missing"


def test_verify_is_read_only_paged_and_local(tmp_path: Path) -> None:
    from harness_core import files

    s = stream(tmp_path)
    assert s.verify().examined == 0 and not s.root.exists()
    parent = s.append(event(), expected_revision=0).version
    a = s.append(event("a", body=claim(parent)), expected_revision=0).version
    b = s.append(event("b", body=claim(parent)), expected_revision=0).version
    last = s.append(event("both", body=claim(a, b)), expected_revision=0).version
    other = event("other")
    s.append(
        other,
        expected_revision=0,
        preconditions=((other.ref.family, 0), (parent.ref.family, 1)),
    )
    s.invalidate(
        parent.ref,
        "revoked",
        expected_revision=1,
        sequence=2,
        event_id="d" * 32,
        provenance=ORIGIN,
    )
    assert s.check_current(last).status == "invalidated"
    with files.exclusive_lock(s.root / "lock"):
        healthy = s.verify(page_bytes=1)
    assert (
        healthy.examined == healthy.through == healthy.pages == 6
        and not healthy.problems
    )
    with closing(sqlite3.connect(s.root / "history", autocommit=True)) as db:
        db.execute("UPDATE ev SET body=x'FF' WHERE p=1")
    for _ in range(2):
        bad = s.verify(page_bytes=1)
        assert bad.examined == 6 and bad.through == 0
        problem = bad.problems[0]
        assert problem.position == 1 and problem.reason == "decision_payload"
        assert problem.dependents == 3 and problem.build and problem.subject
        assert bad.problems == (problem,)
    with closing(sqlite3.connect(s.root / "history", autocommit=True)) as db:
        db.execute("UPDATE ev SET body=x'FF' WHERE p=2")
    assert [(p.position, p.reason, p.dependents) for p in s.verify().problems] == [
        (1, "decision_payload", 3),
        (2, "decision_payload", 1),
    ]
    assert s.read(other.ref).status == "current"
    assert s.append(event("later"), expected_revision=0).version.position == 7


def test_verify_reports_lost_boundary(tmp_path: Path) -> None:
    s = stream(tmp_path)
    s.append(event(), expected_revision=0)
    with closing(sqlite3.connect(s.root / "history", autocommit=True)) as db:
        db.execute("UPDATE meta SET hi=100")
    assert s.verify().problems and not s.verify().through


def test_interrupted_verification_never_blocks_a_new_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.decisions import history

    s = stream(tmp_path)
    v = s.append(event(), expected_revision=0).version

    def stop(*args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as interrupted:
        interrupted.setattr(history, "resolve", stop)
        with pytest.raises(KeyboardInterrupt):
            s.verify(page_bytes=1)
    assert s.check_current(v).status == "current"
    assert s.append(event("later"), expected_revision=0).version.position == 2
    assert s.verify(page_bytes=1).through == 2


def test_verify_stops_at_its_captured_tip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.decisions import history

    s = stream(tmp_path)
    for i in range(3):
        s.append(event(str(i)), expected_revision=0)
    resolve = history.resolve

    def append_during_verify(*args: Any) -> history.Fact:
        monkeypatch.setattr(history, "resolve", resolve)
        assert s.append(event("later"), expected_revision=0).version.position == 4
        return resolve(*args)

    monkeypatch.setattr(history, "resolve", append_during_verify)
    report = s.verify(page_bytes=1)
    assert report.through == report.examined == report.pages == 3
    assert not report.problems and s.verify().through == 4


def corrupt_new_receipt(patch: pytest.MonkeyPatch) -> None:
    """Only alter the new row. The same reader validates existing parents."""
    from harness_core.decisions import history

    seal = history.Proposal.row

    def wrong(proposal: history.Proposal, *args: Any) -> history.Row:
        return seal(replace(proposal, fp="0" * 64), *args)

    patch.setattr(history.Proposal, "row", wrong)


def test_verify_checks_identity_even_with_broken_ancestry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = stream(tmp_path)
    root = s.append(event(), expected_revision=0).version
    child = s.append(event("child", body=claim(root)), expected_revision=0).version
    with monkeypatch.context() as old:
        corrupt_new_receipt(old)
        s.append(event("last", body=claim(child)), expected_revision=0)
    with closing(sqlite3.connect(s.root / "history", autocommit=True)) as db:
        db.execute("UPDATE ev SET body=x'FF' WHERE p=1")
    assert [
        (p.position, p.reason, p.dependents) for p in s.verify(page_bytes=1).problems
    ] == [
        (1, "decision_payload", 2),
        (3, "decision_identity", 0),
    ]


def test_reader_budget_for_exclusive_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last close and recovery can briefly exclude every other connection."""
    import threading

    s = stream(tmp_path)
    root = s.append(event(), expected_revision=0).version
    original = sqlite3.connect
    opening = threading.Event()

    def notify(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        opening.set()
        return original(*args, **kwargs)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with closing(sqlite3.connect(s.root / "history", autocommit=True)) as holder:
            assert holder.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone() == (
                "exclusive",
            )
            holder.execute("BEGIN EXCLUSIVE")
            assert s.check_current(root, timeout_s=0).gaps == ("busy",)
            monkeypatch.setattr(sqlite3, "connect", notify)
            pending = pool.submit(s.check_current, root)
            assert opening.wait(5)
            with pytest.raises(TimeoutError):
                pending.result(0.05)
            holder.execute("ROLLBACK")
        assert pending.result(5).status == "current"


def test_verify_rejects_an_unsafe_root_without_empty_success(tmp_path: Path) -> None:
    s = stream(tmp_path)
    s.root.parent.mkdir(parents=True)
    s.root.symlink_to(tmp_path)
    assert s.verify().problems[0].reason == "incomplete_history"


@pytest.mark.parametrize(
    "name", ["history-wal", "history-shm", "history", "initialized"]
)
@pytest.mark.parametrize("links", [0, 2])
def test_last_close_can_unlink_only_a_side_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, links: int
) -> None:
    from harness_core.decisions import database

    s = stream(tmp_path)
    root = s.append(event(), expected_revision=0).version
    original = os.stat
    seen = False

    def during_close(path: Any, *args: Any, **kw: Any) -> os.stat_result:
        nonlocal seen
        info = original(path, *args, **kw)
        if path == name and kw.get("dir_fd") is not None:
            seen = True
            return os.stat_result((*info[:3], links, *info[4:]))
        return info

    with database.connection(s.root / "history", write=True):
        monkeypatch.setattr(os, "stat", during_close)
        result = s.check_current(root)
        assert seen
        vanished = links == 0 and name in {"history-wal", "history-shm"}
        assert result.status == ("current" if vanished else "gap")


@pytest.mark.parametrize("cut", ["starting", "initial", "history", "initialized"])
def test_crash_in_first_creation_is_not_history_loss(tmp_path: Path, cut: str) -> None:
    db = stream(tmp_path)
    with worker(tmp_path, "bootstrap-" + cut):
        assert db.read(event().ref, timeout_s=0).status == "missing"
        assert not db.verify().problems
    assert db.read(event().ref).status == "missing"
    assert not db.verify().problems
    assert db.append(event(), expected_revision=0).version.position == 1
