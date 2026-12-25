"""Consume only synthetic references. Recheck a generation even after a successful retry."""

import dataclasses
import datetime as dt
import hashlib
import os
import signal
import sqlite3
import subprocess
import sys
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import clock, files, journal, leak, paths
from harness_core import decisions as d
from harness_core.decisions import database, history
from harness_core.errors import HarnessError


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


TENANT = digest("tenant")
ACME = digest("acme")
SOURCE = digest("policy")
RELEASE = digest("release")
DAY = 86400 * 10**9
ACTOR = digest("actor")
OWNER = digest("owner")
ORIGIN = d.Provenance(
    "policy", SOURCE, digest("source"), OWNER, "person", digest("run")
)
SCOPE = d.Scope(
    policy_version=1,
    workflow=digest("workflow"),
    actor=ACTOR,
    role="writer",
    lead=digest("lead"),
    allowed=("edit",),
    targets=(digest("target"),),
    conditions=(digest("test"),),
    exclusions=(digest("excluded"),),
    expires=clock.utc_stamp(128 * DAY),
)


def store(
    root: Path,
    *,
    tenant: str = TENANT,
    project: str = ACME,
    deny: str = "",
    now: clock.Clock | None = None,
    codec: d.PublicationCodec | None = None,
) -> d.DecisionStore:
    return d.DecisionStore(
        paths.resolve({"HOME": str(root)}),
        tenant,
        project,
        clock=now or clock.ManualClock(0),
        tz=dt.UTC,
        denylist=leak.Denylist.parse(deny),
        stamp_codec=codec,
    )


def event(
    name: str = "main",
    *,
    body: d.Record = SCOPE,
    sequence: int = 1,
    key: str | None = None,
    project: str = ACME,
    tenant: str = TENANT,
    generation: int = 1,
    origin: d.Provenance = ORIGIN,
) -> d.Event:
    data = digest(key or f"{name}-{sequence}")
    ref = d.RecordRef(
        d.DecisionKey(tenant, project, digest("unit"), "edit", generation, data),
        body.kind,
        digest(name),
    )
    event_id = (
        body.publication.event_id
        if isinstance(body, d.Observation) and body.publication
        else data[:32]
    )
    return d.Event(ref, event_id, sequence, origin, body)


def revoke(s: d.DecisionStore, v: d.VersionRef) -> d.Receipt:
    return s.invalidate(
        v.ref,
        "revoked",
        expected_revision=v.revision,
        event_id=digest("withdraw")[:32],
        sequence=2,
        provenance=ORIGIN,
    )


def checkpoint(
    v: d.VersionRef, text: str = "The caller holds the lock from read through write."
) -> d.PremiseCheckpoint:
    return d.PremiseCheckpoint(
        v,
        "approval",
        "edit",
        text,
        digest("contrary"),
        digest("expected"),
        SOURCE,
        digest("bytes"),
        digest("actual"),
        "CONFIRMED",
        "proceed",
        RELEASE,
    )


def observation(v: d.VersionRef) -> d.Observation:
    return d.Observation(
        v,
        "files_present",
        RELEASE,
        digest("runtime"),
        "local",
        "private",
        "writer",
        clock.utc_stamp(0),
        d.ObservationStatus.OK,
        d.Coverage(1, 1),
        (),
    )


def test_replay_does_not_authorize_or_reopen(tmp_path: Path) -> None:
    s = store(tmp_path)
    a = event()
    assert s.read(a.ref).status == "missing"
    assert not s.root.exists()
    with pytest.raises(HarnessError, match="decision_conflict"):
        s.append(a, expected_revision=1)
    first = s.append(a, expected_revision=0)
    assert first.version.revision == first.version.position == 1
    assert s.read(a.ref).trust == "advisory"
    assert s.read(event("missing").ref).status == "missing"
    retry = dataclasses.replace(a, event_id="f" * 32)
    assert not first.replayed
    assert dataclasses.replace(first, replayed=True) == s.append(
        retry, expected_revision=0
    )
    other = dataclasses.replace(event("other"), event_id=a.event_id)
    with pytest.raises(HarnessError, match="decision_event_reused"):
        s.append(other, expected_revision=0)
    with pytest.raises(HarnessError, match="decision_conflict"):
        s.append(retry, expected_revision=1)
    gone = revoke(s, first.version)
    assert gone.version.revision == gone.version.position == 2
    assert s.check_current(first.version).status == "invalidated"
    with pytest.raises(HarnessError, match="decision_conflict"):
        s.append(event(key="late"), expected_revision=2)
    with pytest.raises(HarnessError, match="decision_conflict"):
        s.append(event(sequence=3), expected_revision=2)
    assert s.verify().through == 2
    assert s.append(a, expected_revision=0) == dataclasses.replace(first, replayed=True)
    assert s.append(retry, expected_revision=0) == dataclasses.replace(
        first, replayed=True
    )
    assert revoke(s, first.version) == dataclasses.replace(gone, replayed=True)
    assert s.read(a.ref).invalidation == "revoked"
    fresh = s.append(event(sequence=3, generation=2), expected_revision=2)
    assert s.check_current(fresh.version).status == "current"
    assert s.check_current(first.version).status != "current"


def test_scope_and_expiry(tmp_path: Path) -> None:
    now = clock.ManualClock(0)
    s = store(tmp_path, now=now)
    v = s.append(event(), expected_revision=0).version
    narrow = dataclasses.replace(SCOPE, parent=v)
    grant = dataclasses.replace(
        ORIGIN, source="delegation", actor=SCOPE.actor, role=SCOPE.role
    )
    s.append(event("child", body=narrow, origin=grant), expected_revision=0)
    for wider in (
        dataclasses.replace(narrow, conditions=()),
        dataclasses.replace(narrow, exclusions=()),
        dataclasses.replace(narrow, targets=(digest("other"),)),
        dataclasses.replace(narrow, role="lead"),
        dataclasses.replace(narrow, expires=clock.utc_stamp(129 * DAY)),
    ):
        with pytest.raises(HarnessError):
            s.append(event("bad", body=wider, origin=grant), expected_revision=0)
    now.set(128 * DAY)
    assert s.check_current(v).invalidation == "expired"
    assert not s.verify().problems
    assert s.check_current(v).invalidation == "expired"


@pytest.mark.parametrize(
    "protected", ["production", "elevate_reviewer", "approve_unit"]
)
def test_assertion_cannot_grant(tmp_path: Path, protected: Any) -> None:
    s = store(tmp_path)
    with pytest.raises(HarnessError):
        s.append(
            event(
                origin=dataclasses.replace(ORIGIN, source="file", role="writer"),
                body=dataclasses.replace(SCOPE, allowed=("edit", protected)),
            ),
            expected_revision=0,
        )
    reported = event(
        origin=dataclasses.replace(ORIGIN, source="person"),
        body=dataclasses.replace(SCOPE, allowed=("edit", protected)),
    )
    s.append(reported, expected_revision=0)
    assert not s.verify().problems
    assert s.read(reported.ref).trust == "advisory"


@pytest.mark.parametrize("different", ["tenant", "project"])
def test_isolation(tmp_path: Path, different: str) -> None:
    options: dict[str, Any] = {different: digest("example")}
    s = store(tmp_path)
    t = store(tmp_path, **options)
    a = event()
    b = event(**options)
    one = s.append(a, expected_revision=0)
    two = t.append(b, expected_revision=0)
    assert one.version.event_id == two.version.event_id
    with pytest.raises(HarnessError):
        t.read(a.ref)
    with pytest.raises(HarnessError):
        t.append(
            event("foreign", body=checkpoint(one.version), **options),
            expected_revision=0,
        )
    with files.exclusive_lock(s.root / "lock"):
        assert t.read(b.ref, timeout_s=0).status == "current"
    assert not journal.read_since(s.root.parent.parent / "journal", s.root.name).entries


@pytest.mark.parametrize(
    "unsafe",
    [
        "git status",
        "read the file ./private",
        "open https" + "://example.invalid",
        "password" + "=abc",
        "run $(echo unsafe)",
        "user: hello\nassistant: yes",
        "Bearer " + "a" * 25,
        "double && command",
        "copy C:\\example\\file",
    ],
)
def test_refuse_shapes(tmp_path: Path, unsafe: str) -> None:
    s = store(tmp_path)
    parent = s.append(event(), expected_revision=0).version
    with pytest.raises(HarnessError) as err:
        s.append(
            event("decision", body=checkpoint(parent, unsafe)), expected_revision=0
        )
    assert unsafe not in str(err.value)
    assert s.verify().through == 1


@contextmanager
def sql_work(stream: d.DecisionStore | None = None) -> Generator[Counter[str]]:
    """Count real SQL statements and bytes returned to Python, including empty results."""
    counts: Counter[str] = Counter()
    connect = sqlite3.connect
    listdir = os.listdir

    def trace(sql: str) -> None:
        op = sql.split(None, 1)[0].upper()
        if op in ("SELECT", "WITH"):
            counts["index_reads"] += 1
        elif op in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            counts["sql_writes"] += 1
            counts["bytes_written"] += len(sql.encode())

    def row(_: sqlite3.Cursor, values: tuple[Any, ...]) -> tuple[Any, ...]:
        counts["sql_rows"] += 1
        counts["bytes_read"] += sum(
            len(item) if isinstance(item, bytes) else len(str(item).encode())
            for item in values
        )
        return values

    def instrument(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(trace)
        db.row_factory = row
        return db

    def local(fd: int) -> list[str]:
        assert stream is not None and type(fd) is int
        assert os.path.samestat(stream.root.stat(), os.fstat(fd))
        counts["stream_checks"] += 1
        return listdir(fd)

    with patch.object(sqlite3, "connect", instrument):
        if stream is None:
            yield counts
        else:
            with patch.object(os, "listdir", local):
                yield counts


def test_failed_replay_is_never_an_empty_success(tmp_path: Path) -> None:
    s = store(tmp_path)
    a = s.append(event(), expected_revision=0).version
    with database.connection(s.root / "history", write=True) as db:
        db.execute("DELETE FROM meta")
    for _ in range(2):
        assert s.verify().problems and s.check_current(a).status == "gap"
    with pytest.raises(HarnessError):
        s.append(event("other"), expected_revision=0)


def test_uncommitted_tip_is_invisible_to_readers(tmp_path: Path) -> None:
    s = store(tmp_path)
    pin = s.append(event(), expected_revision=0).version
    with database.connection(s.root / "history", write=True) as db:
        with database.transaction(db, s.root):
            db.execute("UPDATE meta SET hi=100")
            assert s.check_current(pin, timeout_s=0).status == "current"
    assert s.verify().through == 1


def _worker() -> None:
    from unittest.mock import patch

    mode, root, num = sys.argv[1:]
    s = store(Path(root))
    scope = s.read(event().ref).version
    assert scope is not None
    name = f"distinct-{num}" if mode == "distinct" else "observed"
    a = event(name, body=observation(scope), sequence=int(num) + 1)
    if mode == "mutant":
        # Bypass both the CAS and the uniqueness collision. Giving each
        # contender its own revision must let a second writer win.
        original = history.Proposal.row

        def forged(proposal: history.Proposal, *args: Any) -> history.Row:
            return original(dataclasses.replace(proposal, expected=int(num)), *args)

        patch("harness_core.decisions.contract.compare_revision").start()
        patch.object(history.Proposal, "row", forged).start()
    print("ready", flush=True)
    assert sys.stdin.buffer.read(1) == b"x"
    try:
        s.append(a, expected_revision=0)
    except HarnessError as exc:
        print(str(exc), flush=True)
    else:
        print("won", flush=True)


def _start(root: Path, mode: str, index: int = 0) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, __file__, mode, str(root), str(index)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )


def _reap(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    child.wait(timeout=5)
    for stream in (child.stdin, child.stdout):
        if stream:
            stream.close()


@pytest.mark.parametrize("mode", ["race"])
@pytest.mark.parametrize("writers", [4])
def test_processes_one_revision(
    tmp_path: Path, mode: str, fs_type: str, writers: int
) -> None:
    import select

    s = store(tmp_path)
    s.append(event(), expected_revision=0)
    children: list[subprocess.Popen[bytes]] = []
    try:
        for i in range(writers):
            children.append(_start(tmp_path, mode, i))
        for child in children:
            assert child.stdout and select.select([child.stdout], [], [], 12)[0]
            assert child.stdout.readline() == b"ready\n"
        for child in children:
            assert child.stdin
            child.stdin.write(b"x")
            child.stdin.flush()
            if mode == "mutant" and child is children[0]:
                # Admit the lowest sequence first so producer ordering cannot mask a skipped compare.
                child.wait(timeout=10)
        out = [child.communicate(timeout=10)[0].decode().strip() for child in children]
        assert all(child.returncode == 0 for child in children)
    finally:
        for child in children:
            _reap(child)
    wins = out.count("won")
    print(
        f"{mode} winners={wins} conflicts={out.count('error code=decision_conflict')}"
    )
    if mode == "mutant":
        assert wins > 1
    else:
        assert wins == 1 and out.count("error code=decision_conflict") == writers - 1
        report = s.verify()
        assert report.through == 2 and not report.problems


if __name__ == "__main__":
    _worker()


def test_damaged_head_cannot_reset_revision(tmp_path: Path) -> None:
    s = store(tmp_path)
    first = s.append(event(), expected_revision=0)
    with database.connection(s.root / "history", write=True) as db:
        db.execute("UPDATE ev SET body=x'FF'")
    assert s.check_current(first.version).gaps
    with pytest.raises(HarnessError):
        s.append(event(key="other"), expected_revision=0)
    assert s.verify().problems[0].position == 1


def test_failed_sql_write_never_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = store(tmp_path)
    v = s.append(event(), expected_revision=0).version
    connect = sqlite3.connect

    def limit(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        assert db.execute(f"PRAGMA max_page_count={pages}").fetchone() == (pages,)
        return db

    big = event(
        "wide",
        body=dataclasses.replace(
            SCOPE, targets=tuple(digest(str(i)) for i in range(1000))
        ),
    )
    with monkeypatch.context() as limited:
        limited.setattr(sqlite3, "connect", limit)
        with pytest.raises(HarnessError, match="decision_gap"):
            s.append(big, expected_revision=0)
    assert s.check_current(v).status == "current"
    assert s.read(big.ref).status == "missing" and s.verify().through == 1
    assert s.append(big, expected_revision=0).version.position == 2


def test_lost_answer_never_replays_history(tmp_path: Path) -> None:
    s = store(tmp_path)
    pending = event()
    original = s.append(pending, expected_revision=0)
    with patch.object(s, "verify", side_effect=AssertionError), sql_work(s) as work:
        result = s.append(
            dataclasses.replace(pending, event_id="e" * 32), expected_revision=0
        )
    assert result.replayed and result.version == original.version
    assert work["index_reads"] == 3 and not work["sql_writes"]
