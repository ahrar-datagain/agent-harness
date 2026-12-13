"""Decision history invariants across reader generations and overlapping requests."""

import hashlib
import sqlite3
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast, get_args
from unittest.mock import patch

import pytest

from harness_core import decisions as d
from harness_core import publication
from harness_core.decisions import contract, database, history, model
from harness_core.errors import HarnessError

from .test_store import (
    ORIGIN,
    checkpoint,
    claim,
    digest,
    event,
    observation,
    revoke,
    store,
)


def test_a_meaning_change_needs_a_revalidation_path() -> None:
    # Do not publish a rule change until bounded reads can prove old intervals.
    assert model.MEANING == 4, "Implement interval revalidation before changing meaning"


@pytest.mark.parametrize("kind", ["clean", "adverse", "refused"])
def test_new_rules_cannot_certify_unexamined_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    original = observation(root)
    pins: list[d.VersionRef] = []
    for i in range(1, 7):
        body = original
        if kind == "adverse" and i == 3:
            body = replace(body, outcome=d.ObservationStatus.FAILED, gaps=("failed",))
        pins.append(
            db.append(
                event("probe", body=body, sequence=i), expected_revision=i - 1
            ).version
        )
    old = db.check_current(pins[0])
    assert old.fate and old.fate.worst
    assert old.fate.worst.cause == ("failed" if kind == "adverse" else "replaced")
    monkeypatch.setattr(model, "MEANING", model.MEANING + 1)
    if kind == "refused":
        validate = model.Event.validate

        def stricter(item: d.Event) -> None:
            validate(item)
            model.require(item.event_id != pins[3].event_id)

        monkeypatch.setattr(model.Event, "validate", stricter)
    newer = store(tmp_path)
    earlier = newer.check_current(pins[0])
    assert earlier.status == "gap" and earlier.fate is None
    assert newer.check_many(tuple(pins))[0] == earlier
    assert newer.check_current(pins[-1]).status == "current"
    assert newer.check_current(root).status == "current"
    # First and head are both decoded. No skipped event in this shorter interval.
    tail = newer.check_current(pins[-3])
    if kind != "refused":
        assert tail.fate and tail.fate.first and tail.fate.first.version == pins[-2]


def rewrite(
    db: d.DecisionStore, pos: int, alter: Callable[[history.Row], history.Row]
) -> None:
    """Keep the other seals valid so each test exercises just the chosen rule."""
    with database.connection(db.root / "history", write=True) as conn:
        with database.transaction(conn, db.root):
            rows = [
                history.Row(*r)
                for r in conn.execute(
                    f"SELECT {history.COLUMNS} FROM ev WHERE p>=? ORDER BY p", (pos,)
                )
            ]
            first = alter(rows[0])
            updated: list[history.Row] = []
            for row in rows:
                item = first if not updated else row._replace(prev=updated[-1].seal)
                updated.append(item._replace(seal=item.checksum(db.root.name)))
            conn.execute("DELETE FROM ev WHERE p>=?", (pos,))
            conn.executemany(history.INSERT, updated)
            conn.execute("UPDATE meta SET tip=?", (updated[-1].seal,))
            conn.execute("COMMIT")


def stable_views(db: d.DecisionStore, pins: list[d.VersionRef]) -> list[d.View]:
    alone = [db.check_current(pin) for pin in pins]
    for order in (
        list(range(len(pins))),
        [1, 0],
        [*reversed(range(len(pins))), 0, 1, 0],
    ):
        together = db.check_many(tuple(pins[i] for i in order))
        for i, view in zip(order, together, strict=True):
            # View equality omits fate and PinFate equality omits parents.
            assert asdict(view) == asdict(alone[i])
    return alone


@pytest.mark.parametrize("kind", ["future", "legacy", "publication"])
def test_unreadable_interior_is_local_and_batch_independent(
    tmp_path: Path, kind: str
) -> None:
    writer = store(tmp_path, codec=publication.PublicationStamp)
    child = None
    anchor = writer.append(event("anchor"), expected_revision=0).version
    pins: list[d.VersionRef] = []
    for i in range(1, 7):
        sample = event(sequence=i, generation=i)
        if kind == "publication":
            obs = observation(anchor)
            if i == 3:
                stamp = publication.publication_stamp(
                    zone="UTC", clock=writer.clock, event_id=sample.event_id
                )
                obs = replace(obs, subject="publication", publication=stamp)
            sample = event(body=obs, sequence=i, generation=i)
        pins.append(writer.append(sample, expected_revision=i - 1).version)
        if i == 1:
            child = writer.append(
                event("child", body=claim(pins[0])), expected_revision=0
            ).version
    assert writer.check_current(pins[0]).invalidation == "superseded"
    if kind == "future":
        rewrite(
            writer, pins[2].position, lambda r: r._replace(meaning=model.MEANING + 1)
        )
    elif kind == "legacy":

        def legacy(row: history.Row) -> history.Row:
            with patch.object(d.Event, "validate", return_value=None):
                past = replace(
                    d.decode(row.body.decode()),
                    provenance=replace(ORIGIN, source="file", role="writer"),
                )
            raw = d.encode(past).encode()
            return row._replace(
                meaning=1,
                body=raw,
                h=hashlib.sha256(raw).hexdigest(),
                fp=contract.fingerprint(past, row.idem, ()),
            )

        rewrite(writer, pins[2].position, legacy)
    reader = store(tmp_path)
    assert child is not None
    answers = stable_views(reader, [*pins, child, anchor])
    assert all(answers[i].gaps for i in (0, 1, 2, 6))
    assert answers[5].status == answers[7].status == "current"
    if kind == "publication":
        assert writer.check_current(pins[0]).invalidation == "superseded"


@pytest.mark.parametrize("kind", ["withdrawn", "failed"])
def test_unselected_adverse_between_clean_first_and_head(
    tmp_path: Path, kind: str
) -> None:
    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    good = observation(root)
    one = db.append(event("obs", body=good), expected_revision=0).version
    two = db.append(event("obs", body=good, sequence=2), expected_revision=1).version
    if kind == "withdrawn":
        three = db.invalidate(
            two.ref,
            "wrong_scope",
            expected_revision=2,
            event_id=digest("gone")[:32],
            sequence=3,
            provenance=ORIGIN,
        ).version
    else:
        failed = replace(good, outcome=d.ObservationStatus.FAILED, gaps=("failed",))
        three = db.append(
            event("obs", body=failed, sequence=3), expected_revision=2
        ).version
    four = db.append(
        event("obs", body=good, generation=2, sequence=4), expected_revision=3
    ).version
    fate = db.check_current(one).fate
    assert fate and fate.first and fate.first.version == two
    assert fate.worst and fate.worst.version == three and fate.worst.cause == kind
    stable_views(db, [one, two, three, four])


@pytest.mark.parametrize("reverse", [False, True])
def test_withdrawn_parent_precedes_later_failed_sibling(
    tmp_path: Path, reverse: bool
) -> None:
    db = store(tmp_path)
    a = db.append(event("a"), expected_revision=0).version
    b = db.append(event("b"), expected_revision=0).version
    obs = observation(b)
    right = db.append(event("obs", body=obs), expected_revision=0).version
    parents = (right, a) if reverse else (a, right)
    proof = db.append(event("proof", body=claim(*parents)), expected_revision=0).version
    gone = revoke(db, a).version
    failed = replace(obs, outcome=d.ObservationStatus.FAILED, gaps=("failed",))
    db.append(event("obs", body=failed, sequence=2), expected_revision=1)
    fate = db.check_current(proof).fate
    assert fate and fate.interruption == d.PinChange(gone, "withdrawn", "revoked")
    assert tuple(p.pin for p in fate.parents) == parents


def test_resealed_predecessor_cannot_break_the_chain(tmp_path: Path) -> None:
    db = store(tmp_path)
    db.append(event("one"), expected_revision=0)
    v = db.append(event("two"), expected_revision=0).version
    rewrite(db, v.position, lambda r: r._replace(prev="f" * 64))
    assert db.check_current(v).gaps
    assert db.verify().problems


def test_sealed_successor_must_follow_its_original(tmp_path: Path) -> None:
    db = store(tmp_path)
    v = db.append(event(), expected_revision=0).version
    with patch.object(contract, "check_order"):
        db.append(event(sequence=2), expected_revision=1)
    assert db.check_current(v).gaps
    assert db.verify().problems


def test_resealed_class_is_checked_independently(tmp_path: Path) -> None:
    db = store(tmp_path)
    v = db.append(event(), expected_revision=0).version
    assert not db.verify().problems
    with patch.object(contract, "signal", return_value="failed"):
        report = db.verify()
    assert [(p.position, p.reason) for p in report.problems] == [
        (v.position, "decision_classification")
    ]


def test_closed_invalidation_names() -> None:
    expected = set[str]().union(*model.INVALIDATIONS.values()) | {"withdrawn", "failed"}
    assert set(get_args(d.Invalidation)) == expected
    with pytest.raises(HarnessError):
        d.View("invalidated", invalidation=cast(Any, "unknown"))


def test_unpublished_bootstrap_reads_like_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = store(tmp_path)
    reader = store(tmp_path)
    barriers: list[str] = []
    from harness_core.decisions.storage import sync

    def inspect(path: Path, *, directory: bool = False) -> None:
        sync(path, directory=directory)
        if not (db.root / "initialized").exists():
            barriers.append(path.name)
            for budget in (0, contract.READ_BUDGET):
                answer = reader.read(event().ref, timeout_s=budget)
                assert answer.status == "missing" or answer.gaps == ("busy",)
            assert not reader.verify().problems

    monkeypatch.setattr(database, "sync", inspect)
    db.append(event(), expected_revision=0)
    assert {"starting", "initial"} <= set(barriers)
    assert reader.read(event().ref).status == "current"


def test_abandoned_empty_bootstrap(tmp_path: Path) -> None:
    db = store(tmp_path)
    db._init()  # pyright: ignore[reportPrivateUsage]
    assert db.read(event().ref).status == "missing"
    assert not db.verify().problems
    assert not db.append(event(), expected_revision=0).replayed


@pytest.mark.parametrize(
    "op", ["unchanged", "invalidate", "rebind", "live", "both", "parent"]
)
def test_moved_ancestor_only_blocks_a_live_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    db = store(tmp_path)
    old = db.append(event(), expected_revision=0).version
    other = db.append(event("other"), expected_revision=0).version
    child = db.append(event("child", body=claim(old)), expected_revision=0).version
    sibling = db.append(event("sibling", body=claim(old)), expected_revision=0).version
    original = database.transaction

    @contextmanager
    def race(conn: sqlite3.Connection, path: Path) -> Generator[None]:
        monkeypatch.setattr(database, "transaction", original)
        revoke(store(tmp_path), old)
        with original(conn, path):
            yield

    def append() -> d.Receipt:
        if op == "invalidate":
            return db.invalidate(
                child.ref,
                "invalid_proof",
                expected_revision=1,
                event_id=digest("close")[:32],
                sequence=2,
                provenance=ORIGIN,
            )
        if op == "rebind":
            return db.append(
                event("child", body=claim(other), sequence=2), expected_revision=1
            )
        if op == "parent":
            return db.append(event("leaf", body=claim(child)), expected_revision=0)
        if op == "live":
            return db.append(
                event("next"),
                expected_revision=0,
                preconditions=((child.ref.family, 1),),
            )
        checks: tuple[contract.Precondition, ...] = (
            (child.ref.family, 1, "unchanged"),
        )
        if op == "both":
            checks += ((sibling.ref.family, 1),)
        return db.append(event("next"), expected_revision=0, preconditions=checks)

    monkeypatch.setattr(database, "transaction", race)
    if op in ("parent", "both", "live"):
        with pytest.raises(HarnessError, match="decision_conflict"):
            append()
    else:
        assert not append().replayed


@pytest.mark.parametrize(
    "fault", ["class", "impact", "extra", "trigger", "edge", "view", "old"]
)
def test_unexpected_shape_is_not_an_empty_or_writable_store(
    tmp_path: Path, fault: str
) -> None:
    db = store(tmp_path)
    db.append(event(), expected_revision=0)
    with closing(sqlite3.connect(db.root / "history", autocommit=True)) as raw:
        if fault == "class":
            raw.execute("DROP INDEX pin_changes")
            raw.execute(
                "CREATE INDEX pin_changes ON ev(f, (CASE WHEN op='invalidate' THEN 'withdrawn' ELSE 'replaced' END), rev ASC)"
            )
        elif fault == "impact":
            raw.execute("DROP INDEX impact")
        elif fault == "extra":
            raw.execute("CREATE TABLE unexpected(p INTEGER)")
        elif fault == "trigger":
            raw.execute(
                "CREATE TRIGGER unexpected AFTER INSERT ON ev BEGIN SELECT 1; END"
            )
        elif fault == "view":
            raw.execute("CREATE VIEW unexpected AS SELECT p FROM ev")
        elif fault == "edge":
            raw.execute("INSERT INTO edge VALUES(2,0,1)")
        else:
            raw.execute("UPDATE meta SET fmt=1")
    report = db.verify()
    assert report.problems
    if fault == "old":
        assert report.problems[0].reason == "decision_format"
    with pytest.raises(HarnessError):
        db.append(event("next"), expected_revision=0)
    with closing(sqlite3.connect(db.root / "history")) as raw:
        assert raw.execute("SELECT COUNT(*) FROM ev").fetchone() == (1,)


def test_verification_refuses_a_symlink_above_an_absent_root(tmp_path: Path) -> None:
    db = store(tmp_path)
    db.paths.state.mkdir(parents=True, mode=0o700)
    db.paths.decisions_dir.symlink_to(tmp_path)
    assert db.read(event().ref).gaps
    assert db.verify().problems


def test_verify_requires_engine_integrity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = store(tmp_path)
    db.append(event(), expected_revision=0)
    connect = sqlite3.connect

    class Fault(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if "integrity_check" in sql.lower():
                return super().execute("SELECT 'synthetic error'")
            return super().execute(sql, parameters)

    def bad(*args: Any, **kw: Any) -> sqlite3.Connection:
        return connect(*args, **kw, factory=Fault)

    monkeypatch.setattr(sqlite3, "connect", bad)
    assert db.verify().problems


def test_unchanged_requires_intact_head(tmp_path: Path) -> None:
    db = store(tmp_path)
    v = db.append(event(), expected_revision=0).version
    with database.connection(db.root / "history", write=True) as conn:
        conn.execute("UPDATE ev SET body=x'FF'")
    conditions: tuple[contract.Precondition, ...] = (
        (v.ref.family, 1),
        (v.ref.family, 1, "unchanged"),
    )
    for condition in conditions:
        with pytest.raises(HarnessError, match="decision_conflict"):
            db.append(event("next"), expected_revision=0, preconditions=(condition,))
    assert db.read(event("next").ref).status == "missing"


def test_problem_metadata_is_screened_before_serialization(tmp_path: Path) -> None:
    db = store(tmp_path)
    db.append(event(), expected_revision=0)
    rewrite(
        db, 1, lambda row: row._replace(codec="bad/private-test", build="private-test")
    )
    (issue,) = db.verify().problems
    assert issue.build is issue.codec is None and "private-test" not in repr(issue)


def test_independent_chain_failures_have_linear_impact_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts: list[int] = []
    for size in (64, 128):
        db = store(tmp_path / str(size))
        prev = db.append(event(), expected_revision=0).version
        for i in range(1, size):
            prev = db.append(
                event(str(i), body=claim(prev)), expected_revision=0
            ).version
        with database.connection(db.root / "history", write=True) as conn:
            conn.execute("UPDATE ev SET body=x'FF'")
        steps = 0
        connect = sqlite3.connect

        def step() -> int:
            nonlocal steps
            steps += 1
            return 0

        def instrument(*args: Any, **kw: Any) -> sqlite3.Connection:
            conn = connect(*args, **kw)
            conn.set_progress_handler(step, 1)
            return conn

        with monkeypatch.context() as tracing:
            tracing.setattr(sqlite3, "connect", instrument)
            report = db.verify()
        assert [p.dependents for p in report.problems] == list(reversed(range(size)))
        counts.append(steps)
    assert 0 < counts[1] < 3 * counts[0], counts


def test_reader_version_requirement_is_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = store(tmp_path)
    db.append(event(), expected_revision=0)
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 43, 0))
    assert db.read(event().ref).gaps == ("decision_sqlite_version",)
    assert db.verify().problems[0].reason == "decision_sqlite_version"


def test_sql_snapshot_stays_fixed_during_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    other = db.append(event("other", body=claim(root)), expected_revision=0).version
    start, committed = Event(), Event()
    connect = sqlite3.connect
    armed = False

    def write() -> None:
        assert start.wait(8)
        revoke(store(tmp_path), root)
        committed.set()

    def observe(*args: Any, **kw: Any) -> sqlite3.Connection:
        conn = connect(*args, **kw)
        if "mode=ro" in str(args[0]):

            def row(cur: sqlite3.Cursor, data: tuple[Any, ...]) -> tuple[Any, ...]:
                nonlocal armed
                if cur.description[0][0] == "asked":
                    armed = True
                return data

            def during() -> int:
                if armed and not start.is_set():
                    start.set()
                    if not committed.wait(8):
                        return 1
                return 0

            conn.row_factory = row
            conn.set_progress_handler(during, 1)
        return conn

    with ThreadPoolExecutor(1) as pool, monkeypatch.context() as watch:
        watch.setattr(sqlite3, "connect", observe)
        future = pool.submit(write)
        prior = db.check_many((root, other))
        future.result(timeout=10)
        assert armed and committed.is_set()
        assert all(v.status == "current" for v in prior)
    assert all(v.status == "invalidated" for v in db.check_many((root, other)))


@pytest.mark.parametrize("kind", ["probe", "answer", "claim"])
@pytest.mark.parametrize("changed", [False, True])
def test_adjacent_content_and_restoration(
    tmp_path: Path, kind: str, changed: bool
) -> None:
    db = store(tmp_path)
    pins: list[d.VersionRef] = []
    # One more repeat after restoration hides the change from both endpoints.
    for i in range(1, 6):
        grant = db.append(
            event(generation=i, sequence=i), expected_revision=i - 1
        ).version
        contrary = changed and i == 3
        body: d.Record
        if kind == "probe":
            obs = observation(grant)
            body = (
                replace(obs, coverage=d.Coverage(1, 1, result=digest("other")))
                if contrary
                else obs
            )
        elif kind == "answer":
            body = checkpoint(grant, "Contradiction." if contrary else "Approved.")
        else:
            body = claim(grant)
        item = event(
            "fact",
            body=body,
            generation=i,
            sequence=i,
            origin=replace(ORIGIN, run=digest(f"run-{i}")),
        )
        pins.append(db.append(item, expected_revision=i - 1).version)
    fate = db.check_current(pins[0]).fate
    assert fate and fate.first and fate.first.cause == "replaced"
    assert fate.worst == fate.first and fate.interruption is None
    if changed or kind == "claim":
        witness = fate.witness("changed")
        assert witness and witness.version == (pins[-1] if kind == "claim" else pins[3])
    else:
        assert fate.witness("changed") is None
        repeat = fate.witness("repeat")
        assert repeat and repeat.version == pins[-1]
    stable_views(db, pins)
    assert not db.verify(page_bytes=1).problems


def test_explicit_withdrawal_survives_ordinary_release(tmp_path: Path) -> None:
    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version

    def slot(i: int, phase: str, grant: d.VersionRef) -> d.VersionRef:
        original = event("slot", body=observation(grant), generation=i, sequence=i)
        assignment = d.Assignment.from_dict(
            {"destination": digest("dest"), "role": "reviewer", "phase": phase}
        )
        unsuccessful = phase == "unresolved"
        body = replace(
            observation(grant),
            subject="assignment",
            assignment=assignment,
            outcome=d.ObservationStatus.FAILED
            if unsuccessful
            else d.ObservationStatus.OK,
            gaps=("failed",) if unsuccessful else (),
        )
        ref = replace(original.ref, key=replace(original.ref.key, action="assign"))
        return db.append(
            replace(original, ref=ref, body=body), expected_revision=i - 1
        ).version

    first = slot(1, "confirmed", root)
    bad = slot(2, "unresolved", root)
    gone = db.invalidate(
        bad.ref,
        "wrong_scope",
        expected_revision=2,
        event_id=digest("withdraw")[:32],
        sequence=3,
        provenance=ORIGIN,
    ).version
    fresh = db.append(event(generation=2, sequence=2), expected_revision=1).version
    end = slot(4, "released", fresh)
    fate = db.check_current(first).fate
    assert fate and fate.worst == fate.interruption == d.PinChange(end, "withdrawn")
    assert fate.witness("withdrawal") == d.PinChange(gone, "withdrawn", "wrong_scope")
    assert fate.witness("unresolved") == d.PinChange(bad, "failed")
    assert fate.witness("released") == fate.worst
    stable_views(db, [first, bad, gone, end])


def test_class_disagreement_under_new_seal(tmp_path: Path) -> None:
    db = store(tmp_path)
    db.append(event(), expected_revision=0)
    rewrite(db, 1, lambda row: row._replace(tag="same"))
    assert [issue.reason for issue in db.verify().problems] == [
        "decision_classification"
    ]


def test_other_request_cannot_supply_a_forged_pins_witness(tmp_path: Path) -> None:
    db = store(tmp_path)
    one = db.append(event(), expected_revision=0).version
    other = db.append(event("unrelated"), expected_revision=0).version
    with database.connection(db.root / "history", write=True) as conn:
        conn.execute("UPDATE ev SET body=x'FF' WHERE p=?", (other.position,))
    fake = replace(one, position=other.position)
    a, b = stable_views(db, [fake, other])
    assert a.gaps and not a.unproved
    assert b.gaps and b.unproved == other


def test_stamp_requirement_follows_the_original_graph(tmp_path: Path) -> None:
    db = store(tmp_path, codec=publication.PublicationStamp)
    root = db.append(event(), expected_revision=0).version
    stamp = publication.publication_stamp(
        zone="UTC", clock=db.clock, event_id=digest("stamp")[:32]
    )
    special = db.append(
        event(
            "pub",
            body=replace(observation(root), subject="publication", publication=stamp),
        ),
        expected_revision=0,
    ).version
    parent = db.append(
        event("parent", body=claim(special)), expected_revision=0
    ).version
    source: list[d.VersionRef] = []
    for i in range(1, 7):
        source.append(
            db.append(
                event("proof", body=claim(parent if i == 3 else root), sequence=i),
                expected_revision=i - 1,
            ).version
        )
    assert db.check_current(source[0]).fate
    reader = store(tmp_path)
    old = reader.check_current(source[0])
    assert old.gaps and old.unproved == source[2]
    assert reader.check_current(source[-1]).status == "current"
    rewrite(db, parent.position, lambda row: row._replace(requirement=database.PLAIN))
    assert any(
        p.position == parent.position and p.reason == "decision_classification"
        for p in db.verify().problems
    )


def test_released_and_withdrawn_are_independent_classes() -> None:
    assert set(get_args(d.PinClass)) == set(contract.CAUSE)
    assert len(contract.CAUSE) == 10


def test_descendants_match_an_independent_fold_across_overlapping_paths(
    tmp_path: Path,
) -> None:
    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    pins = [root]
    ancestors = [set[int]()]
    for i in range(1, 35):
        parents = {i // 2, (i * 7 + 1) % i, i // 3}
        versions = [pins[k] for k in sorted(parents)]
        body = claim(*versions, versions[-1])
        pins.append(
            db.append(event(f"claim-{i}", body=body), expected_revision=0).version
        )
        ancestors.append(parents.union(*(ancestors[k] for k in parents)))
    with database.connection(db.root / "history", write=True) as conn:
        conn.execute("UPDATE ev SET body=x'FF'")
    expected = [sum(i in a for a in ancestors) for i in range(len(pins))]
    for size in (1, 10000000):
        report = db.verify(page_bytes=size)
        assert [p.dependents for p in report.problems] == expected


def test_reverse_order_and_all_slot_classes_remain_distinct(tmp_path: Path) -> None:
    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    pins: list[d.VersionRef] = []
    for number, phase in enumerate(
        ("confirmed", "released", "reserved", "unresolved", "released"), 1
    ):
        template = event("slot", body=observation(root), sequence=number)
        slot = d.Assignment.from_dict(
            {"destination": digest("one"), "role": "writer", "phase": phase}
        )
        unsuccessful = number >= 4
        item = replace(
            template,
            ref=replace(template.ref, key=replace(template.ref.key, action="assign")),
            body=replace(
                observation(root),
                subject="assignment",
                assignment=slot,
                outcome=d.ObservationStatus.FAILED
                if unsuccessful
                else d.ObservationStatus.OK,
                gaps=("failed",) if unsuccessful else (),
            ),
        )
        pins.append(db.append(item, expected_revision=number - 1).version)
    gone = db.invalidate(
        pins[-1].ref,
        "wrong_scope",
        expected_revision=5,
        event_id=digest("end")[:32],
        sequence=6,
        provenance=ORIGIN,
    ).version
    fate = db.check_current(pins[0]).fate
    assert fate and fate.witness("withdrawal") == d.PinChange(
        gone, "withdrawn", "wrong_scope"
    )
    assert fate.witness("released") == d.PinChange(pins[1], "withdrawn")
    assert fate.witness("reserved") == d.PinChange(pins[2], "failed")
    assert fate.witness("unresolved") == d.PinChange(pins[3], "failed")
    assert fate.witness("release_failed") == d.PinChange(pins[4], "withdrawn")
    assert not db.verify().problems


def test_repeated_claim_and_corrected_question_are_different(tmp_path: Path) -> None:
    db = store(tmp_path)
    root = db.append(event(), expected_revision=0).version
    body = claim(root)
    one = db.append(event("claim", body=body), expected_revision=0).version
    same = db.append(event("claim", body=body, sequence=2), expected_revision=1).version
    revised = db.append(
        event("claim", body=replace(body, assertion=digest("updated")), sequence=3),
        expected_revision=2,
    ).version
    fate = db.check_current(one).fate
    assert fate and fate.witness("same") == d.PinChange(same, "replaced")
    assert fate.witness("changed") == d.PinChange(revised, "replaced")
    assert not fate.witness("repeat")
    pending = replace(checkpoint(root), verdict="REFUTED", action_taken="withdraw")
    question = db.append(event("question", body=pending), expected_revision=0).version
    answered = db.append(
        event("question", body=checkpoint(root, "A corrected question."), sequence=2),
        expected_revision=1,
    ).version
    answer = db.check_current(question).fate
    assert answer and answer.witness("changed") == d.PinChange(answered, "replaced")
    assert answer.interruption == d.PinChange(question, "withdrawn")
    assert not answer.witness("withdrawal")
