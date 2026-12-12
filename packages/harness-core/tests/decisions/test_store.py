"""Consume only synthetic references. Recheck a generation even after a successful retry."""

import dataclasses
import datetime as dt
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path
from typing import Any, Literal, cast, get_args, get_type_hints

import pytest

from harness_core import clock, files, journal, leak, paths
from harness_core import decisions as d
from harness_core.decisions import model as dm
from harness_core.decisions import storage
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


def claim(*parents: d.VersionRef) -> d.Claim:
    return d.Claim(
        digest("assertion"),
        "behavior",
        "supported",
        "checked",
        ("read",),
        (d.Evidence(digest("evidence"), "outcome"),),
        parents,
        "accepted",
        None,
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
    assert s.rebuild().through == 2
    assert s.append(a, expected_revision=0) == dataclasses.replace(first, replayed=True)
    assert s.append(retry, expected_revision=0) == dataclasses.replace(
        first, replayed=True
    )
    assert revoke(s, first.version) == dataclasses.replace(gone, replayed=True)
    assert s.read(a.ref).invalidation == "revoked"
    fresh = s.append(event(sequence=3, generation=2), expected_revision=2)
    assert s.check_current(fresh.version).status == "current"
    assert s.check_current(first.version).status != "current"


def test_diamond_and_pinned_ancestors(tmp_path: Path) -> None:
    s = store(tmp_path)
    scope = s.append(event(), expected_revision=0).version
    left = s.append(event("left", body=checkpoint(scope)), expected_revision=0).version
    right = s.append(
        event("right", body=observation(scope)), expected_revision=0
    ).version
    both = s.append(
        event("claim", body=claim(left, right)), expected_revision=0
    ).version
    for v in (scope, left, right, both):
        assert s.check_current(v).status == "current"
    with pytest.raises(HarnessError):
        s.append(
            event("bad", body=claim(dataclasses.replace(left, position=1))),
            expected_revision=0,
        )
    revoke(s, scope)
    assert not s.rebuild().gaps
    assert s.check_current(both).status == "invalidated"
    s.append(event(sequence=3, generation=2), expected_revision=2)
    assert s.check_current(both).status == "invalidated"
    with pytest.raises(HarnessError):
        s.append(event("later", body=claim(left)), expected_revision=0)


def _delegation(name: str, parent: d.VersionRef) -> d.Event:
    return event(
        name,
        body=dataclasses.replace(SCOPE, parent=parent),
        origin=dataclasses.replace(
            ORIGIN, source="delegation", actor=SCOPE.actor, role=SCOPE.role
        ),
    )


@pytest.mark.parametrize("source", ["file", "recorder"])
def test_advisory_scope_cannot_delegate(tmp_path: Path, source: str) -> None:
    s = store(tmp_path)
    with pytest.raises(HarnessError, match="decision_authority"):
        event(origin=dataclasses.replace(ORIGIN, source=source, role="writer"))
    base = s.append(event("base"), expected_revision=0).version
    assert s.check_current(base).record == SCOPE
    forged_root = _hand_write_scope_line(
        s,
        name=f"forged-{source}",
        action="edit",
        allowed=("edit",),
        origin_source=source,
        origin_role="writer",
        origin_actor=SCOPE.actor,
        holder_role=SCOPE.role,
        holder_actor=SCOPE.actor,
        lead=SCOPE.lead,
    )
    child = _hand_write_scope_line(
        s,
        name=f"child-{source}",
        action="edit",
        allowed=("edit",),
        origin_source="delegation",
        origin_role=SCOPE.role,
        origin_actor=SCOPE.actor,
        holder_role=SCOPE.role,
        holder_actor=SCOPE.actor,
        lead=SCOPE.lead,
        parent=forged_root,
    )
    report = s.rebuild()
    assert "incomplete_history" in report.gaps and report.through == 1
    assert s.read(forged_root.ref).status != "current"
    assert s.read(child.ref).status != "current"


@pytest.mark.parametrize("source", ["person", "policy"])
def test_delegation_chain_tracks_its_root(tmp_path: Path, source: str) -> None:
    s = store(tmp_path)
    root = event(origin=dataclasses.replace(ORIGIN, source=source))
    parent = s.append(root, expected_revision=0).version
    child = s.append(_delegation("child", parent), expected_revision=0).version
    leaf = _delegation("leaf", child)
    receipt = s.append(leaf, expected_revision=0)
    replay = dataclasses.replace(receipt, replayed=True)
    report = s.rebuild()
    assert report.through == 3 and not report.gaps
    assert s.append(leaf, expected_revision=0) == replay
    assert s.check_current(receipt.version).status == "current"
    revoke(s, parent)
    assert s.append(leaf, expected_revision=0) == replay
    assert s.check_current(receipt.version).status == "invalidated"
    with pytest.raises(HarnessError, match="decision_conflict"):
        s.append(_delegation("later", receipt.version), expected_revision=0)
    report = s.rebuild()
    assert report.through == 4 and not report.gaps
    assert s.check_current(receipt.version).status == "invalidated"


@pytest.mark.parametrize("pending", [False, True], ids=("complete", "preparing"))
def test_legacy_delegation_stops_at_forbidden_edge(
    tmp_path: Path, pending: bool
) -> None:
    s = store(tmp_path)
    with pytest.raises(HarnessError, match="decision_authority"):
        event(origin=dataclasses.replace(ORIGIN, source="file", role="writer"))
    base = s.append(event("base"), expected_revision=0).version
    path = day_file(s)
    prefix = path.stat().st_size
    # Model an old writer that recorded a file-sourced Scope line in either phase.
    # Keep real journal bytes and markers; all recovery runs with the actual checks.
    legacy = _hand_write_scope_line(
        s,
        name="legacy-file-scope",
        action="edit",
        allowed=("edit",),
        origin_source="file",
        origin_role="writer",
        origin_actor=SCOPE.actor,
        holder_role=SCOPE.role,
        holder_actor=SCOPE.actor,
        lead=SCOPE.lead,
        pending=pending,
    )
    history = path.read_bytes()
    assert history.count(b"\n") == 2
    if pending:
        assert s.read(legacy.ref).gaps == ("dirty_preparing",)
    report = s.rebuild()
    assert "incomplete_history" in report.gaps and report.through == 1
    assert report.cursor.offset(path.stem) == prefix
    assert s.check_current(base).gaps == ("incomplete_history",)
    assert s.read(legacy.ref).status != "current"
    with pytest.raises(HarnessError, match="decision_gap"):
        s.append(event("after"), expected_revision=0)
    assert path.read_bytes() == history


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
    assert not s.rebuild().gaps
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
    assert not s.rebuild().gaps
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
    assert s.rebuild().through == 1


def test_free_text_and_pointers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    word = "synthetic" + "orchard"
    s = store(tmp_path, deny=word)
    parent = s.append(event(), expected_revision=0).version
    bad = event(
        "decision", body=checkpoint(parent, f"An unrelated {word} entry disappeared.")
    )
    assert word not in repr(bad)
    with pytest.raises(HarnessError, match="decision_private") as err:
        s.append(bad, expected_revision=0)
    assert (
        word
        not in repr(err.value.args) + repr(err.value) + str(err.value) + caplog.text
    )
    assert not any(
        word.encode() in p.read_bytes() for p in s.root.rglob("*") if p.is_file()
    )
    good = event(
        "decision", body=checkpoint(parent, "Larger examples still need only one read.")
    )
    s.append(good, expected_revision=0)
    rules = leak.Ruleset.local(leak.Denylist.parse(word), classes=leak.STRICT)
    pointer = "t3" + "-thread" + "://v2/" + ("b" * 32) + "/" + ("c" * 32)
    assert not leak.scan_fields(rules, {"source": pointer}).ok
    assert leak.scan_fields(rules, {"source": SOURCE}).ok
    with pytest.raises(HarnessError):
        dataclasses.replace(checkpoint(parent), source=pointer)
    assert store(tmp_path, deny="Larger examples").rebuild().gaps


def test_wire_rejects_bad_nested_data_and_duplicate_keys(tmp_path: Path) -> None:
    s = store(tmp_path)
    base = event()
    parent = s.append(base, expected_revision=0).version
    for body in (SCOPE, checkpoint(parent), observation(parent), claim(parent)):
        a = event("test", body=body)
        raw = d.encode(a)
        assert d.decode(raw) == a
        for invalid in (
            raw + " ",
            raw.replace('"sequence":1', '"sequence":true'),
            raw.replace('"sequence":1', '"sequence":1,"sequence":1'),
            raw.replace('"body":{', '"body":{"prompt":"unsafe",'),
            raw.replace('"actor":', '"other":'),
            raw.replace("agent-harness/decision/1", "agent-harness/decision/2"),
            raw.replace('"sequence":1', '"sequence":NaN'),
        ):
            assert invalid != raw
            with pytest.raises(HarnessError):
                d.decode(invalid)
    with pytest.raises(HarnessError):
        dataclasses.replace(observation(parent), coverage=d.Coverage(1, 0))
    with pytest.raises(HarnessError):
        dataclasses.replace(checkpoint(parent), verdict="REFUTED")
    assert set(d.ObservationStatus) == {"ok", "failed", "unmeasured", "degraded"}
    for kind in (
        "files_present",
        "skill_discovered",
        "entry_read",
        "behavior_exercised",
        "transport_enforced",
    ):
        missing = dataclasses.replace(
            observation(parent),
            subject=kind,
            coverage=d.Coverage(1, 0),
            outcome=d.ObservationStatus.UNMEASURED,
            gaps=("unmeasured",),
        )
        assert d.decode(d.encode(event(body=missing))).body == missing


def test_publication_conformance(tmp_path: Path) -> None:
    from harness_core.publication import CONFORMANCE_CASES, PublicationStamp

    for case, wire, valid in CONFORMANCE_CASES:
        s = store(tmp_path / case, codec=PublicationStamp)
        v = s.append(event(), expected_revision=0).version
        if not valid:
            with pytest.raises(HarnessError):
                d.publication(wire, PublicationStamp)
            continue
        stamp = d.publication(wire, PublicationStamp)
        assert stamp.to_dict() == wire
        attached = dataclasses.replace(
            observation(v), publication=stamp, subject="publication"
        )
        a = dataclasses.replace(event("pub", body=attached), event_id=stamp.event_id)
        assert d.decode(d.encode(a), stamp_codec=PublicationStamp) == a
        with pytest.raises(HarnessError):
            d.decode(d.encode(a))
        s.append(a, expected_revision=0)
        assert not s.rebuild().gaps
        assert s.read(a.ref).record == attached
        assert store(tmp_path / case).read(a.ref).gaps


def day_file(s: d.DecisionStore) -> Path:
    return next(s.root.glob("*.jsonl"))


def test_partial_is_a_crash_under_shared_lock(tmp_path: Path) -> None:
    s = store(tmp_path)
    a = event()
    v = s.append(a, expected_revision=0)
    with day_file(s).open("ab") as stream:
        stream.write(b'{"v":')
    result = journal.read_since(s.root.parent, s.root.name)
    assert len(result.entries) == 1 and result.skipped.total == 0
    assert s.read(a.ref).gaps
    assert s.check_current(v.version).status == "gap"
    for _ in range(2):
        report = s.rebuild()
        assert report.through == 1 and report.gaps
        old = s.read(a.ref)
        assert old.gaps and old.record == a.body and old.status == "gap"
    with pytest.raises(HarnessError, match="decision_gap"):
        s.append(event("other"), expected_revision=0)


@pytest.mark.parametrize(
    "damage",
    [
        "marker",
        "day",
        "middle",
        "last",
        "reorder",
        "symlink",
        "torn",
        "foreign",
        "unknown",
        "digest",
        "unreadable",
    ],
)
def test_failed_replay_is_never_an_empty_success(
    tmp_path: Path, damage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = store(tmp_path)
    for index in range(3):
        s.append(event(str(index)), expected_revision=0)
    target = event("0").ref
    path = day_file(s)
    a, b, c = path.read_bytes().splitlines(keepends=True)
    if damage == "marker":
        (s.root / "commit.json").unlink()
        assert s.read(target).gaps == ("missing_marker",)
    elif damage == "day":
        path.unlink()
    elif damage == "symlink":
        path.rename(path.with_suffix(".old"))
        path.symlink_to(path.with_suffix(".old"))
    elif damage == "unreadable":

        def unavailable(*args: object, **kwargs: object) -> None:
            raise OSError

        monkeypatch.setattr(journal, "read_since", unavailable)
    elif damage == "foreign":
        journal.JournalWriter(
            s.root.parent, clock=clock.ManualClock(0), tz=dt.UTC
        ).append(
            session=s.root.name,
            kind="system",
            provider="harness",
            source="decision",
            text="{}",
        )
    else:
        raw = {
            "middle": a + c,
            "last": a + b,
            "reorder": b + a + c,
            "torn": a + b[:12] + b"\n" + c,
            "unknown": a + b.replace(b"decision/1", b"decision/9") + c,
            "digest": a + b.replace(ACTOR.encode(), digest("forgery").encode()) + c,
        }[damage]
        assert raw != a + b + c
        path.write_bytes(raw)
    assert s.rebuild().gaps
    assert s.read(target).status == "gap"
    assert s.rebuild().gaps


def test_days_pages_spill_and_deleted_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = clock.ManualClock(0)
    s = store(tmp_path, now=now)
    real = journal.read_since
    pages: list[bool] = []

    def read(*args: Any, **kwargs: Any) -> journal.Batch:
        kwargs["max_bytes"] = journal.LINE_MAX
        batch = real(*args, **kwargs)
        pages.append(batch.more)
        return batch

    monkeypatch.setattr(journal, "read_since", read)
    for index in range(30):
        now.set((index % 2) * DAY)
        s.append(event(str(index)), expected_revision=0)
    large = event(
        "large",
        body=dataclasses.replace(
            SCOPE, targets=tuple(digest(str(i)) for i in range(600))
        ),
    )
    s.append(large, expected_revision=0)
    assert len(list(s.root.glob("*.jsonl"))) == 2
    assert any((s.root / "spill").iterdir())
    for path in s.root.glob("*/heads/*/*.json"):
        path.unlink()
    assert s.read(large.ref).status != "current"
    report = s.rebuild()
    assert report.through == 31 and not report.gaps and any(pages)
    assert s.read(large.ref).record == large.body
    next((s.root / "spill").iterdir()).unlink()
    assert s.rebuild().gaps


def test_lock_boundary_and_busy_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = store(tmp_path)
    a = event()
    appended, release = threading.Event(), threading.Event()
    real = journal.JournalWriter.append

    def pause(writer: journal.JournalWriter, **kwargs: Any) -> journal.Appended:
        result = real(writer, **kwargs)
        appended.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(journal.JournalWriter, "append", pause)
    with ThreadPoolExecutor(2) as pool:
        try:
            writing = pool.submit(s.append, a, expected_revision=0)
            assert appended.wait(3)
            assert (
                json.loads((s.root / "commit.json").read_bytes())["phase"]
                == "preparing"
            )
            assert s.read(a.ref, timeout_s=0).gaps == ("busy",)
            reading = pool.submit(s.read, a.ref, timeout_s=3)
            assert reading.result(1).gaps == ("busy",)
        finally:
            release.set()
        receipt = writing.result(5)
        assert s.read(a.ref).version == receipt.version


def _worker() -> None:
    from unittest.mock import patch

    mode, root, num = sys.argv[1:]
    s = store(Path(root))
    if mode in {"race", "mutant"}:
        scope = s.read(event().ref).version
        assert scope is not None
        a = event("observed", body=observation(scope), sequence=int(num) + 1)
        if mode == "mutant":

            def skip_compare(*args: object) -> None:
                pass

            patch(
                "harness_core.decisions.contract.compare_revision", skip_compare
            ).start()
        print("ready", flush=True)
        assert sys.stdin.buffer.read(1) == b"x"
        try:
            s.append(a, expected_revision=0)
        except HarnessError as exc:
            print(str(exc), flush=True)
        else:
            print("won", flush=True)
        return
    write = os.write

    def fault(fd: int, data: bytes) -> int:
        data = bytes(data)
        if b'"source":"decision"' in data:
            if mode == "pause":
                print("prepared", flush=True)
                assert sys.stdin.buffer.read(1) == b"x"
            if mode == "partial":
                write(fd, data[:18])
                os._exit(51)
            if mode == "full":
                write(fd, data)
                os._exit(51)
        if (
            mode == "commit"
            and b'"phase":"complete"' in data
            or mode == "index"
            and b'"revision":1' in data
            and b'"phase"' not in data
            and b'"source":"decision"' not in data
        ):
            os._exit(51)
        return write(fd, data)

    with patch.object(os, "write", fault):
        s.append(event("pending"), expected_revision=0)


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


@pytest.mark.parametrize("mode", ["partial", "full", "index", "commit"])
def test_crash(tmp_path: Path, mode: str) -> None:
    s = store(tmp_path)
    s.append(event(), expected_revision=0)
    child = _start(tmp_path, mode)
    try:
        assert child.wait(10) == 51
    finally:
        _reap(child)
    dirty = s.read(event().ref)
    assert dirty.gaps == ("dirty_preparing",) and dirty.record is None
    if mode == "full":
        retry = dataclasses.replace(event("pending"), event_id="b" * 32)
        result = s.append(retry, expected_revision=0)
        assert result.replayed and result.version.event_id == event("pending").event_id
    replay = s.rebuild()
    if mode == "partial":
        assert replay.gaps and replay.through == 1
    else:
        assert not replay.gaps and replay.through == 2
        assert s.append(event("pending"), expected_revision=0).version.position == 2
        assert s.rebuild().through == 2


@pytest.mark.parametrize("mode", ["mutant", "race"])
def test_ten_processes_one_revision(tmp_path: Path, mode: str, fs_type: str) -> None:
    import select

    s = store(tmp_path)
    s.append(event(), expected_revision=0)
    children: list[subprocess.Popen[bytes]] = []
    try:
        for i in range(10):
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
        assert wins == 1 and out.count("error code=decision_conflict") == 9
        report = s.rebuild()
        assert report.through == 2 and not report.gaps


if __name__ == "__main__":
    _worker()


def _cost(fn: Any) -> dict[str, int]:
    import fcntl
    import socket
    import tracemalloc
    from collections import Counter
    from contextlib import ExitStack
    from unittest.mock import patch

    counts: Counter[str] = Counter()

    def spy(target: Any, name: str) -> Any:
        real = getattr(target, name)

        def counted(*args: Any, **kwargs: Any) -> Any:
            counts[name] += 1
            if name in {"open", "read_state", "atomic_write"}:
                for key in (
                    "heads",
                    "validity",
                    "receipts",
                    "events",
                    "days",
                    "commit.json",
                ):
                    if key in Path(args[0]).parts:
                        counts[key] += 1
            out = real(*args, **kwargs)
            if name in {"read", "pread"}:
                counts["bytes_read"] += len(out)
            if name == "write":
                counts["bytes_written"] += out
            return out

        return counted

    with ExitStack() as stack:
        for module, names in (
            (os, "open read write pread listdir scandir fsync"),
            (fcntl, "flock"),
            (journal, "read_since"),
            (files, "read_state atomic_write"),
            (subprocess, "Popen"),
            (socket, "socket"),
        ):
            for name in names.split():
                stack.enter_context(patch.object(module, name, spy(module, name)))
        tracemalloc.start()
        start = time.perf_counter_ns()
        cpu = time.process_time_ns()
        try:
            fn()
        finally:
            counts["cpu_us"] = (time.process_time_ns() - cpu) // 1000
            counts["wall_us"] = (time.perf_counter_ns() - start) // 1000
            counts["peak_bytes"] = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
    return dict(counts)


def _flat(one: dict[str, int], many: dict[str, int]) -> bool:
    for key in one.keys() | many.keys():
        if key in ("peak_bytes", "cpu_us", "wall_us"):
            continue
        if key in ("read_since", "listdir", "scandir", "Popen", "socket"):
            if one.get(key) or many.get(key):
                return False
        elif key.startswith("bytes"):
            if many[key] > one[key] + 256:
                return False
        elif one.get(key, 0) != many.get(key, 0):
            return False
    return True


def test_cost_controls(tmp_path: Path) -> None:
    def write(n: int) -> None:
        files.atomic_write(tmp_path / "map", json.dumps(list(range(n))).encode())

    assert not _flat(_cost(lambda: write(1)), _cost(lambda: write(1000)))
    assert not _flat(_cost(lambda: None), _cost(lambda: list(tmp_path.iterdir())))


@pytest.mark.parametrize("group", ["same", "other", "children"])
def test_bounded_invalidation(tmp_path: Path, group: str, fs_type: str) -> None:
    costs: list[dict[str, int]] = []
    for n in (1, 1000):
        root = tmp_path / str(n)
        s = store(root)
        parent = s.append(event(), expected_revision=0).version
        selected = s.append(
            event("selected", body=checkpoint(parent)), expected_revision=0
        ).version
        options: dict[str, Any] = (
            {"project": digest("example"), "tenant": digest("other")}
            if group == "other"
            else {}
        )
        target = store(root, **options)
        body = observation(parent) if group == "children" else SCOPE
        # Only bulk fixture setup omits flushes. Measured operations below use real fsync.
        from unittest.mock import patch

        def skip_fixture_flush(fd: int) -> None:
            pass

        from harness_core.decisions.storage import Index

        def omit_fixture_barriers(index: Index) -> None:
            # All names and bytes were already published by atomic_write.
            # Do not start a parallel fsync pool for each fixture record.
            index.changed.clear()
            index.directories.clear()

        with (
            patch.object(files, "_sync", skip_fixture_flush),
            patch.object(Index, "flush", omit_fixture_barriers),
        ):
            for i in range(n):
                target.append(event(str(i), body=body, **options), expected_revision=0)
        # Keep directory state identical. A cold shard creation otherwise adds
        # directory opens and parent syncs in the smaller fixture only.
        generation = json.loads((s.root / "commit.json").read_bytes())["generation"]
        for group_name in ("events", "receipts", "revisions", "validity"):
            for prefix in range(256):
                (s.root / generation / group_name / f"{prefix:02x}").mkdir(
                    mode=0o700, exist_ok=True
                )
        fresh = store(root)
        for action, fn in (
            ("current", lambda: fresh.check_current(selected)),
            ("revoke", lambda: revoke(fresh, parent)),
            ("invalid", lambda: s.check_current(selected)),
        ):
            sample = _cost(fn)
            print(f"{group} n={n} {action} {json.dumps(sample, sort_keys=True)}")
            costs.append(sample)
        assert s.check_current(selected).status == "invalidated"
        if group == "same":
            pending = event(generation=2, sequence=3)
            _interrupt_after_line(s, pending, 2)

            def retry() -> None:
                receipt = s.append(pending, expected_revision=2)
                assert receipt.replayed and receipt.version.revision == 3

            sample = _cost(retry)
            print(
                f"{group} n={n} retry {json.dumps(sample, sort_keys=True)}", flush=True
            )
            costs.append(sample)
    width = len(costs) // 2
    for i in range(width):
        assert _flat(costs[i], costs[i + width])


def test_durable_exclusive_hold_and_read_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fs_type: str
) -> None:
    import fcntl
    import statistics

    s = store(tmp_path)
    scope = s.append(event(), expected_revision=0).version
    inode = (s.root / "lock").stat().st_ino
    durations: list[int] = []
    real = fcntl.flock
    started = 0

    def measure(fd: int, op: int) -> None:
        nonlocal started
        real(fd, op)
        if (
            threading.current_thread() is threading.main_thread()
            and os.fstat(fd).st_ino == inode
        ):
            if op & fcntl.LOCK_EX:
                started = time.monotonic_ns()
            if op & fcntl.LOCK_UN:
                durations.append(time.monotonic_ns() - started)

    monkeypatch.setattr(fcntl, "flock", measure)

    def read_continuously() -> tuple[int, int, int]:
        dirty = busy = 0
        total = 0
        while not stop.is_set():
            view = s.check_current(scope)
            assert view.status == "current" or view.gaps in (
                ("busy",),
                ("dirty_preparing",),
            )
            busy += int(view.gaps == ("busy",))
            dirty += int(view.gaps == ("dirty_preparing",))
            total += 1
        return busy, dirty, total

    stop = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        reader = pool.submit(read_continuously)
        try:
            for i in range(200):
                s.append(event(str(i), body=observation(scope)), expected_revision=0)
        finally:
            stop.set()
        busy, dirty, total = reader.result(10)
    p99 = statistics.quantiles(durations, n=100, method="inclusive")[98]
    print(
        f"holds={len(durations)} p99_ns={p99:.0f} twice_s={p99 * 2 / 1e9:.6f} busy={busy} dirty={dirty} reads={total}"
    )
    assert total > 0 and len(durations) == 200 and dirty == 0


def test_missing_head_cannot_reset_revision(tmp_path: Path) -> None:
    s = store(tmp_path)
    first = s.append(event(), expected_revision=0)
    (head,) = s.root.glob("*/heads/*/*.json")
    head.unlink()
    assert s.check_current(first.version).gaps
    with pytest.raises(HarnessError):
        s.append(event(key="other"), expected_revision=0)
    assert not s.rebuild().gaps
    assert s.check_current(first.version).status == "current"


def test_invalidated_reason_vocabulary(tmp_path: Path) -> None:
    s = store(tmp_path)
    parent = s.append(event(), expected_revision=0).version
    rows = (
        (
            SCOPE,
            (
                "revoked",
                "superseded",
                "wrong_owner",
                "missing_identity",
                "failed_condition",
                "wider_scope",
                "expired",
            ),
        ),
        (
            checkpoint(parent),
            (
                "changed_input",
                "contrary_observation",
                "new_constraint",
                "reader_rejection",
            ),
        ),
        (
            observation(parent),
            (
                "wrong_scope",
                "missing_artifact",
                "unknown_capability",
                "failed_producer",
                "intervening_change",
                "stale_observation",
            ),
        ),
        (
            claim(parent),
            (
                "stale_dependency",
                "wrong_revision",
                "open_blocker",
                "skipped_case",
                "invalid_proof",
            ),
        ),
    )
    for record, reasons in rows:
        for reason in reasons:
            v = s.append(event(reason, body=record), expected_revision=0).version
            data = digest(reason)
            s.invalidate(
                v.ref,
                reason,
                expected_revision=1,
                event_id=data[:32],
                sequence=2,
                provenance=ORIGIN,
            )
            assert s.check_current(v).invalidation == reason
    assert not s.rebuild().gaps
    with pytest.raises(HarnessError):
        s.invalidate(
            parent.ref,
            "wrong_revision",
            expected_revision=1,
            event_id=digest("wrong")[:32],
            sequence=2,
            provenance=ORIGIN,
        )


def test_matching_stage_does_not_replace_gate_evidence(tmp_path: Path) -> None:
    s = store(tmp_path)
    parent = s.append(event(), expected_revision=0).version
    gate = d.Gate(SOURCE, 0, 0, "junit", False, "ZERO-RUN")
    with pytest.raises(HarnessError):
        dataclasses.replace(gate, verdict="ok")
    for item in (
        gate,
        d.Gate(SOURCE, 0, 0, "none", False, "UNCOUNTED"),
        d.Gate(SOURCE, 1, 1, "summary", False, "red"),
    ):
        failed = dataclasses.replace(
            observation(parent),
            subject="gate",
            gate=item,
            outcome=d.ObservationStatus.FAILED,
            gaps=("failed",),
        )
        assert d.decode(d.encode(event(body=failed))).body == failed
    finding = d.Finding(
        "F-1",
        "HIGH",
        "open",
        1,
        "absence",
        SOURCE,
        0,
        "checks",
        (ACTOR,),
        "anchored",
        "c" * 40,
    )
    with pytest.raises(HarnessError):
        dataclasses.replace(finding, line=1)
    for stage in ("written", "checked", "reviewed", "live"):
        item = dataclasses.replace(
            claim(parent),
            stage=stage,
            finding=finding,
            status="gap",
            next_owner=ACTOR,
            disposition="open",
        )
        assert d.decode(d.encode(event(body=item))).body == item


@pytest.mark.parametrize("fault", ["short", "sync"])
def test_failed_journal_write_never_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    s = store(tmp_path)
    v = s.append(event(), expected_revision=0).version
    inode = day_file(s).stat().st_ino
    write = os.write
    sync = os.fsync

    def short(fd: int, data: bytes) -> int:
        return write(fd, data[:18] if os.fstat(fd).st_ino == inode else data)

    def failed(fd: int) -> None:
        if os.fstat(fd).st_ino == inode:
            raise OSError
        sync(fd)

    with monkeypatch.context() as patch:
        if fault == "short":
            patch.setattr(os, "write", short)
        else:
            patch.setattr(os, "fsync", failed)
        with pytest.raises(HarnessError):
            revoke(s, v)
    assert s.check_current(v).status == "gap"
    report = s.rebuild()
    if fault == "short":
        assert report.gaps
    else:
        assert not report.gaps and s.check_current(v).status == "invalidated"


def test_premise_limits_and_alarm(tmp_path: Path) -> None:
    assert d.Limits().premise_bytes == 320
    for limit in (320, 160):
        s = d.DecisionStore(
            paths.resolve({"HOME": str(tmp_path / str(limit))}),
            TENANT,
            ACME,
            denylist=leak.Denylist.empty(),
            clock=clock.ManualClock(0),
            tz=dt.UTC,
            limits=d.Limits(premise_bytes=limit),
        )
        p = s.append(event(), expected_revision=0).version
        for size in (limit * 4 // 5 - 1, limit * 4 // 5, limit, limit + 1):
            t = "É" + "a" * (size - 2)
            a = event(str(size), body=checkpoint(p, t))
            if size > limit:
                with pytest.raises(
                    HarnessError, match="decision_premise_too_long"
                ) as err:
                    s.append(a, expected_revision=0)
                assert t not in str(err.value)
            else:
                r = s.append(a, expected_revision=0)
                assert r.premise_bytes == size and r.near_limit == (
                    5 * size >= 4 * limit
                )
                assert s.read(a.ref).record == a.body


def test_rollover_and_fragment_only_day(tmp_path: Path) -> None:
    class Midnight:
        reads = 0

        def now_ns(self) -> int:
            self.reads += 1
            return DAY - 1 if self.reads == 1 else DAY

        def monotonic_ns(self) -> int:
            return 0

    now = Midnight()
    s = store(tmp_path, now=now)
    s.append(event(), expected_revision=0)
    assert now.reads == 1
    assert day_file(s).stem == clock.local_date(DAY - 1, dt.UTC).isoformat()
    (s.root / f"{clock.local_date(DAY, dt.UTC)}.jsonl").write_bytes(b"{")
    assert s.rebuild().gaps


def test_same_input_across_records_and_missing_validity(tmp_path: Path) -> None:
    s = store(tmp_path)
    a = event(key="input")
    parent = s.append(a, expected_revision=0).version
    other = dataclasses.replace(
        event("other", key="input", body=checkpoint(parent)), event_id="a" * 32
    )
    assert s.append(other, expected_revision=0).version.position == 2
    for p in s.root.glob("*/validity/*/*.json"):
        p.unlink()
    assert s.read(other.ref).gaps == ("missing_validity_entry",)
    assert not s.rebuild().gaps


def test_lease_change_between_read_and_assignment(tmp_path: Path) -> None:
    s = store(tmp_path)
    leader = s.append(event(), expected_revision=0).version
    original = event("assignment", body=observation(leader))
    family = leader.ref.family
    assert (
        s.read_family(family.unit, family.action, family.kind, family.record_id).version
        == leader
    )
    with ThreadPoolExecutor(1) as pool:
        pool.submit(revoke, s, leader).result(timeout=10)
    with pytest.raises(HarnessError, match="decision_conflict"):
        s.append(original, expected_revision=0, preconditions=[(family, 1)])
    assert s.read(original.ref).status == "missing"
    assert s.check_many([leader])[0].status == "invalidated"
    assert d.VersionRef.from_dict(leader.to_dict()) == leader


def test_publication_sync_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.decisions import storage

    s = store(tmp_path)
    actual = storage.sync
    calls: list[tuple[Path, bool]] = []

    def record(
        path: Path, *, directory: bool = False, expected: int | None = None
    ) -> None:
        actual(path, directory=directory, expected=expected)
        calls.append((path, directory))

    monkeypatch.setattr(storage, "sync", record)
    s.append(event(), expected_revision=0)
    assert [flag for _, flag in calls] == sorted(flag for _, flag in calls)
    directories = [p for p, flag in calls if flag]
    assert directories and len(set(directories)) == len(directories)
    assert all(p.parent in directories for p, flag in calls if not flag)

    def failed(
        path: Path, *, directory: bool = False, expected: int | None = None
    ) -> None:
        if "receipts" in path.parts:
            raise OSError
        actual(path, directory=directory, expected=expected)

    monkeypatch.setattr(storage, "sync", failed)
    with pytest.raises(HarnessError):
        s.append(event("other"), expected_revision=0)
    assert s.read(event().ref).gaps == ("dirty_preparing",)


def test_confirmed_assignment_stays_historical_after_transfer(tmp_path: Path) -> None:
    s = store(tmp_path)
    leader = dataclasses.replace(SCOPE, allowed=("edit", "assign"), role="lead")
    first = s.append(event(body=leader), expected_revision=0).version
    assignment = d.Assignment("writer", "confirmed", digest("candidate"))
    body = dataclasses.replace(
        observation(first), subject="assignment", assignment=assignment
    )
    ref = d.RecordRef(
        d.DecisionKey(TENANT, ACME, digest("unit"), "assign", 1, digest("reserve")),
        "observation",
        digest("writer"),
    )
    version = s.append(
        d.Event(ref, "c" * 32, 1, ORIGIN, body),
        expected_revision=0,
        preconditions=[(first.ref.family, 1)],
    ).version
    revoke(s, first)
    older = s.read_family(ref.key.unit, "assign", "observation", ref.record_id)
    assert (
        older.status == "invalidated"
        and older.record == body
        and older.version == version
        and older.sequence == 1
    )
    current = s.append(
        event(body=leader, generation=2, sequence=3), expected_revision=2
    ).version
    ref = dataclasses.replace(
        ref,
        key=dataclasses.replace(
            ref.key, scope_revision=2, input_digest=digest("transfer")
        ),
    )
    successor = d.Event(
        ref, "e" * 32, 2, ORIGIN, dataclasses.replace(body, parent=current)
    )
    with pytest.raises(HarnessError, match="decision_conflict"):
        s.append(successor, expected_revision=1, preconditions=[(first.ref.family, 1)])
    transferred = s.append(
        successor, expected_revision=1, preconditions=[(current.ref.family, 3)]
    )
    assert s.check_current(transferred.version).status == "current"
    assert not s.rebuild().gaps


def test_killed_writer_changes_gap_remedy(tmp_path: Path) -> None:
    import select

    s = store(tmp_path)
    s.append(event(), expected_revision=0)
    child = _start(tmp_path, "pause")
    try:
        assert child.stdout and select.select([child.stdout], [], [], 12)[0]
        assert child.stdout.readline() == b"prepared\n"
        assert s.read(event().ref).gaps == ("busy",)
    finally:
        _reap(child)
    assert s.read(event().ref).gaps == ("dirty_preparing",)
    assert d.GAP_REMEDIES["busy"] == "retry_later"
    assert d.GAP_REMEDIES["dirty_preparing"] == "rebuild"


@pytest.mark.parametrize("again", [False, True])
def test_probe_races_a_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, again: bool
) -> None:
    from harness_core.decisions.storage import Marker, Pending

    s = store(tmp_path)
    a = event()
    v = s.append(a, expected_revision=0).version
    mark = Marker.from_dict(files.read_state(s.root / "commit.json"))
    dirty = dataclasses.replace(
        mark,
        phase="preparing",
        pending=Pending(
            2, "e" * 32, SOURCE, "1970-01-01", mark.end, clock.utc_stamp(0)
        ),
    )
    moving = dataclasses.replace(mark, generation="f" * 32)
    sequence = iter((dirty, mark, mark, moving if again else mark))
    monkeypatch.setattr(s, "_marker", lambda: next(sequence))
    view = s.read(a.ref)
    if again:
        assert view.gaps == ("busy",)
    else:
        assert view.version == v


def test_gap_vocabulary_is_closed() -> None:
    from typing import cast, get_args

    from harness_core.decisions import store as backend

    with pytest.raises(HarnessError, match="decision_invalid"):
        backend._gap(cast(Any, "unknown"))  # pyright: ignore[reportPrivateUsage]
    assert set(d.GAP_REMEDIES) == set(get_args(d.GapReason))
    for key in get_args(d.GapReason):
        assert backend._gap(key).gaps == (key,)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(HarnessError, match="decision_invalid"):
        d.View("gap", gaps=(cast(Any, "unknown"),))


def test_empty_snapshot_is_an_error(tmp_path: Path) -> None:
    s = store(tmp_path)
    for corrupt in (False, True):
        if corrupt:
            s.append(event(), expected_revision=0)
            (s.root / "commit.json").write_bytes(b"{")
        with pytest.raises(HarnessError) as err:
            s.check_many(())
        assert str(err.value) == "error code=decision_empty_batch"


def test_view_status_is_closed() -> None:
    from typing import get_args, get_type_hints

    assert set(get_args(get_type_hints(d.View)["status"])) == {
        "missing",
        "gap",
        "current",
        "held",
        "invalidated",
    }
    with pytest.raises(HarnessError):
        d.View("closed")  # pyright: ignore[reportArgumentType]


def test_two_crash_probes_do_not_block_or_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    s = store(tmp_path)
    a = event()
    s.append(a, expected_revision=0)
    child = _start(tmp_path, "full")
    try:
        assert child.wait(10) == 51
    finally:
        _reap(child)
    before = (s.root / "commit.json").read_bytes()
    real = fcntl.flock
    together = threading.Barrier(2)

    def overlap(fd: int, op: int) -> None:
        real(fd, op)
        assert op == (fcntl.LOCK_SH | fcntl.LOCK_NB)
        together.wait(timeout=3)

    monkeypatch.setattr(fcntl, "flock", overlap)
    with ThreadPoolExecutor(2) as pool:
        views = [pool.submit(s.read, a.ref) for _ in range(2)]
        assert all(
            result.result(timeout=5).gaps == ("dirty_preparing",) for result in views
        )
    assert (s.root / "commit.json").read_bytes() == before


def test_public_binding_types() -> None:
    from typing import get_args, get_type_hints

    for record, field, name in (
        (d.PremiseCheckpoint, "phase", "Phase"),
        (d.Observation, "venue", "Venue"),
        (d.Observation, "mode", "Mode"),
    ):
        assert name in d.__all__
        alias = getattr(d, name)
        assert get_args(alias) and alias == get_type_hints(record)[field]


def test_damaged_page_keeps_verified_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tracemalloc

    s = store(tmp_path)
    a = event()
    s.append(a, expected_revision=0)
    path = day_file(s)
    good = path.stat().st_size
    budget = 2 * journal.LINE_MAX
    damage = 128 * budget
    with path.open("ab") as tail:
        tail.write(b"x" * damage)

    real = journal.read_since
    peaks: list[int] = []
    sizes: list[int] = []

    def bounded(*args: Any, **kwargs: Any) -> journal.Batch:
        tracemalloc.start()
        try:
            page = real(*args, **kwargs, max_bytes=budget)
            peaks.append(tracemalloc.get_traced_memory()[1])
            sizes.append(page.bytes_read)
            return page
        finally:
            tracemalloc.stop()

    monkeypatch.setattr(journal, "read_since", bounded)
    report = s.rebuild()
    print(
        f"damage={damage} budget={budget} pages={len(sizes)} peak={max(peaks)} max_page={max(sizes)} through={report.through} gaps={report.gaps} skipped={report.skipped}"
    )
    assert max(sizes) <= budget and max(peaks) < damage
    assert report.through == 1 and report.cursor.offset(path.stem) == good
    assert report.pages == 129 and report.skipped == 1
    assert "incomplete_history" in report.gaps
    held = s.read(a.ref)
    assert held.status == "gap" and held.record == a.body


@pytest.mark.parametrize(
    "damage", ["lost", "changed", "truncated", "spill", "mode", "boundary"]
)
def test_verify_requested_history_and_ancestors(tmp_path: Path, damage: str) -> None:
    now = clock.ManualClock(0)
    s = store(tmp_path, now=now)
    # A nonzero source offset and a live, unrelated newer day.
    s.append(event("before"), expected_revision=0)
    a = event()
    if damage == "spill":
        a = dataclasses.replace(
            a,
            body=dataclasses.replace(
                SCOPE, targets=tuple(digest(str(i)) for i in range(600))
            ),
        )
    parent = s.append(a, expected_revision=0).version
    old = day_file(s)
    now.set(DAY)
    child = s.append(
        event("child", body=checkpoint(parent)), expected_revision=0
    ).version
    grandchild = s.append(event("leaf", body=claim(child)), expected_revision=0).version
    unrelated = s.append(event("other"), expected_revision=0).version
    assert not s.rebuild().gaps
    assert all(
        v.status == "current"
        for v in s.check_many((parent, child, grandchild, unrelated))
    )
    if damage == "lost":
        old.unlink()
    elif damage == "spill":
        next((s.root / "spill").iterdir()).unlink()
    elif damage == "mode":
        old.chmod(0o644)
    elif damage == "boundary":
        old.write_bytes(old.read_bytes().replace(b"\n", b"!", 1))
    else:
        raw = old.read_bytes()
        old.write_bytes(raw[:-2] + (b"!\n" if damage == "changed" else b""))
    assert s.check_current(unrelated).status == "current"
    for v in (parent, child, grandchild):
        result = s.check_current(v)
        assert result.status == "gap" and result.gaps == ("incomplete_history",)
        assert result.record is None
    with pytest.raises(HarnessError, match="decision_gap"):
        s.append(event("next", body=checkpoint(parent)), expected_revision=0)
    with pytest.raises(HarnessError, match="decision_gap"):
        s.append(a, expected_revision=0)


@pytest.mark.parametrize("damage", ["mode", "hardlink", "framing"])
def test_rebuild_checks_independent_older_sources(tmp_path: Path, damage: str) -> None:
    now = clock.ManualClock(0)
    s = store(tmp_path, now=now)
    # No parent lookup or later revision will implicitly verify either older record.
    first = s.append(event("first"), expected_revision=0).version
    second = s.append(event("second"), expected_revision=0).version
    old = day_file(s)
    now.set(DAY)
    latest = s.append(event("latest"), expected_revision=0).version
    clean = s.rebuild()
    assert clean.through == 3 and not clean.gaps
    assert all(v.status == "current" for v in s.check_many((first, second, latest)))

    prefix = 0
    if damage == "mode":
        old.chmod(0o644)
    elif damage == "hardlink":
        (tmp_path / "alias").hardlink_to(old)
    else:
        # Keep the second frame's exact length and decoded content, change key order.
        before, frame = old.read_bytes().splitlines(keepends=True)
        record: dict[str, object] = json.loads(frame)
        reordered = dict(reversed(record.items()))
        encoded = json.dumps(reordered, separators=(",", ":")).encode() + b"\n"
        assert encoded != frame and len(encoded) == len(frame)
        old.write_bytes(before + encoded)
        prefix = len(before)
    assert s.check_current(first).status == ("current" if prefix else "gap")
    assert s.check_current(second).gaps == ("incomplete_history",)
    assert s.check_current(latest).status == "current"

    report = s.rebuild()
    assert report.gaps == ("incomplete_history",)
    assert report.through == (1 if prefix else 0)
    assert report.cursor.offset(old.stem) == prefix
    assert json.loads((s.root / "commit.json").read_bytes())["phase"] == "gap"
    assert s.check_current(latest).status != "current"
    if prefix:
        held = s.check_current(first)
        assert held.record == SCOPE and held.gaps == ("incomplete_history",)


def test_unlocated_legacy_projection_needs_rebuild(tmp_path: Path) -> None:
    from harness_core.decisions.storage import digest as checksum

    s = store(tmp_path)
    version = s.append(event(), expected_revision=0).version
    path = next(s.root.glob("*/validity/*/*.json"))
    original = json.loads(path.read_bytes())
    del original["data"]["source"]
    original["digest"] = checksum(["validity", path.stem, original["data"]])
    files.atomic_write(path, json.dumps(original).encode())
    assert s.check_current(version).gaps == ("missing_validity_entry",)
    assert not s.rebuild().gaps
    assert s.check_current(version).status == "current"


def _interrupt_after_line(s: d.DecisionStore, pending: d.Event, revision: int) -> None:
    from unittest.mock import patch

    write = journal.JournalWriter.append

    def interrupt(writer: journal.JournalWriter, **kwargs: Any) -> None:
        write(writer, **kwargs)
        raise OSError

    with (
        patch.object(journal.JournalWriter, "append", interrupt),
        pytest.raises(HarnessError),
    ):
        s.append(pending, expected_revision=revision)
    assert s.read(pending.ref).gaps == ("dirty_preparing",)


def test_one_pending_line_never_replays_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = store(tmp_path)
    s.append(event(), expected_revision=0)
    pending = event("retry")
    _interrupt_after_line(s, pending, 0)

    def forbid(*args: object, **kwargs: object) -> None:
        pytest.fail("foreground journal scan")

    monkeypatch.setattr(journal, "read_since", forbid)
    assert s.append(pending, expected_revision=0).replayed
    assert s.read(pending.ref).status == "current"


def test_rebuild_is_visibly_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = store(tmp_path)
    v = s.append(event(), expected_revision=0).version
    original = journal.read_since

    def inspect(*args: Any, **kwargs: Any) -> journal.Batch:
        during = s.check_current(v)
        assert during.status == "gap" and during.record is None
        return original(*args, **kwargs)

    monkeypatch.setattr(journal, "read_since", inspect)
    assert not s.rebuild().gaps
    assert s.check_current(v).status == "current"


@pytest.mark.parametrize(
    "cut", ["families", "heads", "revisions", "validity", "receipts", "events", "days"]
)
def test_finish_partial_projections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    from harness_core.decisions.storage import Index

    clock_source = clock.ManualClock(0)
    s = store(tmp_path, now=clock_source)
    s.append(event(), expected_revision=0)
    clock_source.set(DAY)
    original = Index.put

    def interrupt(index: Index, group: str, key: str, item: Any) -> None:
        original(index, group, key, item)
        if group == cut:
            raise OSError

    big = event(
        "pending",
        body=dataclasses.replace(
            SCOPE, targets=tuple(digest(str(i)) for i in range(600))
        ),
    )
    with monkeypatch.context() as patch:
        patch.setattr(Index, "put", interrupt)
        with pytest.raises(HarnessError):
            s.append(big, expected_revision=0)
    assert s.read(big.ref).gaps == ("dirty_preparing",)
    clock_source.set(2 * DAY)
    receipt = s.append(dataclasses.replace(big, event_id="d" * 32), expected_revision=0)
    assert receipt.replayed and receipt.version.event_id == big.event_id
    assert s.check_current(receipt.version).record == big.body
    assert len(list(s.root.glob("*.jsonl"))) == 2
    assert s.rebuild().through == 2


@pytest.mark.parametrize("damage", ["extra", "missing", "fragment", "intent", "stamp"])
def test_unproved_intent_stays_held(tmp_path: Path, damage: str) -> None:
    s = store(tmp_path)
    s.append(event(), expected_revision=0)
    pending = event("retry")
    _interrupt_after_line(s, pending, 0)
    path = day_file(s)
    marker = s.root / "commit.json"
    mark = json.loads(marker.read_bytes())
    if damage == "intent":
        mark["pending"]["event_digest"] = digest("different")
        files.atomic_write(marker, json.dumps(mark).encode())
    elif damage == "stamp":
        mark["pending"]["at"] = clock.utc_stamp(DAY)
        files.atomic_write(marker, json.dumps(mark).encode())
    elif damage == "extra":
        with path.open("ab") as tail:
            tail.write(b"{}\n")
    else:
        end = mark["pending"]["expected_prior_offset"]
        path.write_bytes(path.read_bytes()[: end + int(damage == "fragment")])
    before = marker.read_bytes(), path.read_bytes()
    with pytest.raises(HarnessError, match="decision_gap"):
        s.append(pending, expected_revision=0)
    assert before == (marker.read_bytes(), path.read_bytes())
    assert s.read(pending.ref).gaps == ("dirty_preparing",)


def test_killed_rebuild_requires_explicit_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = store(tmp_path)
    a = event()
    v = s.append(a, expected_revision=0).version

    def interrupt(*args: object, **kwargs: object) -> None:
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(journal, "read_since", interrupt)
        with pytest.raises(SystemExit):
            s.rebuild()
    assert s.check_current(v).gaps == ("incomplete_history",)
    with pytest.raises(HarnessError, match="decision_gap"):
        s.append(a, expected_revision=0)
    assert not s.rebuild().gaps
    assert s.check_current(v).status == "current"


def _project_scope() -> d.Event:
    scope = event(
        "authority",
        body=dataclasses.replace(
            SCOPE,
            role="lead",
            lead=ACTOR,
            targets=(ACME,),
            allowed=("edit", "assign", "verify"),
        ),
    )
    key = dataclasses.replace(scope.ref.key, action="assign", unit=ACME)
    return dataclasses.replace(scope, ref=dataclasses.replace(scope.ref, key=key))


@pytest.mark.parametrize(
    ("coverage", "gaps"),
    [
        (d.Coverage(2, 1, SOURCE), ("failed",)),
        (d.Coverage(2, 0, SOURCE, RELEASE), ("failed",)),
        (d.Coverage(2, 0), ("failed",)),
        (d.Coverage(0, 0, SOURCE), ("failed",)),
        (d.Coverage(2, 0, SOURCE), ("unmeasured",)),
        (d.Coverage(2, 0, SOURCE), ("failed", "missing")),
        (d.Coverage(2, 0, SOURCE), ()),
    ],
    ids=(
        "observed",
        "result",
        "no-inventory",
        "empty",
        "wrong-gap",
        "extra-gap",
        "no-gap",
    ),
)
def test_failed_watch_rejects_bad_coverage(
    coverage: d.Coverage, gaps: tuple[d.Gap, ...]
) -> None:
    scope = _project_scope()
    parent = d.VersionRef(scope.ref, 1, scope.event_id, 1)
    with pytest.raises(HarnessError, match="decision_invalid"):
        dataclasses.replace(
            observation(parent),
            subject="watch",
            role="watcher",
            outcome=d.ObservationStatus.FAILED,
            coverage=coverage,
            gaps=gaps,
        )


def _check_watch_constraints(
    item: d.Observation, turn: d.Event, other_ref: d.RecordRef
) -> None:
    from harness_core.publication import publication_stamp

    recorder = turn.provenance
    non_scope = dataclasses.replace(item.parent.ref, kind="observation")
    for change in (
        {"parent": dataclasses.replace(item.parent, ref=non_scope)},
        {"role": "reviewer"},
        {"assignment": d.Assignment("watcher", "confirmed", ACTOR)},
        {"gate": d.Gate(SOURCE, 0, 1, "summary", False, "ok")},
        {"publication": publication_stamp(zone="UTC", clock=clock.ManualClock(0))},
    ):
        with pytest.raises(HarnessError):
            dataclasses.replace(item, **change)
    for invalid in (
        dataclasses.replace(recorder, role="watcher"),
        dataclasses.replace(recorder, source="file"),
    ):
        with pytest.raises(HarnessError):
            dataclasses.replace(turn, body=item, provenance=invalid)
    with pytest.raises(HarnessError):
        dataclasses.replace(turn, body=item, ref=other_ref)


@pytest.mark.parametrize("aborted", [False, True], ids=("completed", "failed"))
def test_watch_observation_is_coverage_only(tmp_path: Path, aborted: bool) -> None:
    s = store(tmp_path)
    scope = event(
        "permission",
        body=dataclasses.replace(SCOPE, allowed=("edit", "watch"), role="watcher"),
    )
    scope = dataclasses.replace(
        scope,
        ref=dataclasses.replace(
            scope.ref, key=dataclasses.replace(scope.ref.key, action="watch")
        ),
    )
    parent = s.append(scope, expected_revision=0).version
    inventory = digest("premises")
    result = digest("answers")
    claimed = dataclasses.replace(
        observation(parent),
        subject="watch",
        role="watcher",
        outcome=d.ObservationStatus.UNMEASURED,
        coverage=d.Coverage(2, 0, inventory),
        gaps=("unmeasured",),
    )
    completed = dataclasses.replace(
        claimed,
        outcome=d.ObservationStatus.OK,
        coverage=d.Coverage(2, 2, inventory, result),
        gaps=(),
    )
    base = event("turn", body=observation(parent))
    recorder = dataclasses.replace(ORIGIN, source="recorder", role="recorder")
    turn = dataclasses.replace(
        base,
        ref=dataclasses.replace(
            base.ref, key=dataclasses.replace(base.ref.key, action="watch")
        ),
        provenance=recorder,
        body=claimed,
    )
    start = s.append(turn, expected_revision=0)
    assert s.check_current(start.version).record == claimed
    bad_scope = dataclasses.replace(
        parent,
        ref=dataclasses.replace(
            parent.ref, key=dataclasses.replace(parent.ref.key, action="read")
        ),
    )
    for change in (
        {"parent": bad_scope},
        {"parent": start.version},
        {"outcome": d.ObservationStatus.FAILED},
        {"outcome": d.ObservationStatus.DEGRADED},
        {"coverage": d.Coverage(0, 0, inventory)},
        {"coverage": d.Coverage(2, 0)},
        {"coverage": d.Coverage(2, 0, inventory, result)},
        {"coverage": d.Coverage(2, 1, inventory)},
        {"gaps": ("unmeasured", "missing")},
        {"gaps": ("missing",)},
    ):
        with pytest.raises(HarnessError):
            dataclasses.replace(claimed, **change)
    for partial in (
        d.Coverage(2, 2, inventory),
        d.Coverage(2, 2, None, result),
        d.Coverage(2, 1, inventory, result),
    ):
        with pytest.raises(HarnessError):
            dataclasses.replace(completed, coverage=partial)
    if aborted:
        # A recorder can close the exact claim after the watch authority retires.
        leadership = s.append(_project_scope(), expected_revision=0).version
        revoke(s, parent)
        assert s.check_current(start.version).status == "invalidated"
        for active in (claimed, completed):
            with pytest.raises(HarnessError):
                dataclasses.replace(active, parent=leadership)
        key = leadership.ref.key
        for wrong_key in (
            parent.ref.key,
            dataclasses.replace(key, unit=digest("unit")),
            dataclasses.replace(key, action="read"),
        ):
            ref = dataclasses.replace(leadership.ref, key=wrong_key)
            with pytest.raises(HarnessError):
                dataclasses.replace(
                    claimed,
                    parent=dataclasses.replace(leadership, ref=ref),
                    outcome=d.ObservationStatus.FAILED,
                    gaps=("failed",),
                )
        terminal = dataclasses.replace(
            claimed,
            parent=leadership,
            outcome=d.ObservationStatus.FAILED,
            gaps=("failed",),
        )
    else:
        terminal = completed
    for item in (claimed, terminal):
        _check_watch_constraints(item, turn, base.ref)
    assert s.check_current(start.version).record == claimed
    done = dataclasses.replace(
        turn, event_id=digest("finish")[:32], sequence=2, body=terminal
    )
    finish = s.append(done, expected_revision=1)
    assert s.check_current(finish.version).record == terminal
    assert s.check_current(start.version).status == "invalidated"
    for action in ("release", "approve", "approve_unit"):
        proposed = event("clearance", body=claim(finish.version))
        with pytest.raises(HarnessError, match="decision_authority"):
            s.append(
                dataclasses.replace(
                    proposed,
                    ref=dataclasses.replace(
                        proposed.ref,
                        key=dataclasses.replace(proposed.ref.key, action=action),
                    ),
                ),
                expected_revision=0,
            )
    report = s.rebuild()
    assert not report.gaps and report.through == (5 if aborted else 3)
    view = s.check_current(finish.version)
    assert view.status == "current" and not view.gaps and view.record == terminal
    assert s.append(done, expected_revision=1) == dataclasses.replace(
        finish, replayed=True
    )


def _hand_write_scope_line(
    s: d.DecisionStore,
    *,
    name: str,
    action: d.Action,
    allowed: tuple[d.Action, ...],
    origin_source: str,
    origin_role: str,
    origin_actor: str,
    holder_role: str,
    holder_actor: str,
    lead: str,
    targets: tuple[str, ...] = (digest("target"),),
    conditions: tuple[str, ...] = (),
    exclusions: tuple[str, ...] = (),
    parent: d.VersionRef | None = None,
    pending: bool = False,
) -> d.VersionRef:
    """Append a valid chain-linked journal line by hand, bypassing Event.validate and _check."""
    key = d.DecisionKey(TENANT, ACME, digest("unit"), action, 1, digest(f"raw-{name}"))
    ref = d.RecordRef(key, "scope", digest(name))
    event_id = digest(f"ev-{name}")[:32]
    event_dict: dict[str, Any] = {
        "ref": ref.to_dict(),
        "event_id": event_id,
        "sequence": 1,
        "provenance": {
            "source": origin_source,
            "source_id": SOURCE,
            "source_digest": digest("source"),
            "actor": origin_actor,
            "role": origin_role,
            "run": digest("run"),
        },
        "body": {
            "policy_version": 1,
            "workflow": digest("workflow"),
            "actor": holder_actor,
            "role": holder_role,
            "lead": lead,
            "allowed": list(allowed),
            "targets": list(targets),
            "conditions": list(conditions),
            "exclusions": list(exclusions),
            "expires": clock.utc_stamp(128 * DAY),
            "parent": parent.to_dict() if parent is not None else None,
        },
    }
    marker_path = s.root / "commit.json"
    old_marker = json.loads(marker_path.read_bytes())
    line_dict: dict[str, Any] = {
        "schema": dm.SCHEMA,
        "position": old_marker["position"] + 1,
        "previous": old_marker["chain"],
        "expected_revision": 0,
        "preconditions": [],
        "event": event_dict,
    }
    raw = journal.encode_line(
        at=clock.utc_stamp(0),
        kind="system",
        provider="harness",
        source="decision",
        session=s.root.name,
        text=dm.canonical(line_dict),
    )
    path = day_file(s)
    with path.open("ab") as fh:
        fh.write(raw)
    if pending:
        new_marker = {
            **old_marker,
            "phase": "preparing",
            "pending": storage.Pending(
                line_dict["position"],
                event_id,
                storage.digest(line_dict),
                old_marker["day"],
                old_marker["end"],
                clock.utc_stamp(0),
            ).to_dict(),
        }
    else:
        new_marker = {
            **old_marker,
            "phase": "complete",
            "position": line_dict["position"],
            "chain": storage.digest(line_dict),
            "event_id": event_id,
            "end": old_marker["end"] + len(raw),
            "pending": None,
        }
    files.atomic_write(marker_path, dm.canonical(new_marker).encode())
    return d.VersionRef(ref, 1, event_id, line_dict["position"])


def test_scope_grant_authority_matrix(tmp_path: Path) -> None:
    sources: tuple[str, ...] = get_args(get_type_hints(d.Provenance)["source"])
    roles: tuple[str, ...] = get_args(d.Role)
    # Closed-set guards: any new source or role added to model.py must be classified here.
    assert set(sources) == {"file", "person", "policy", "delegation", "recorder"}
    assert set(roles) == {
        "lead",
        "deputy",
        "writer",
        "reviewer",
        "watcher",
        "recorder",
        "person",
        "agent",
        "system",
        "reader",
        "admin",
    }

    holder_actor = digest("holder")
    other_actor = digest("other-issuer")
    lead_actor = digest("lead-actor")
    parent_key = d.DecisionKey(TENANT, ACME, digest("unit"), "edit", 1, digest("par"))
    parent_ref = d.VersionRef(
        d.RecordRef(parent_key, "scope", digest("parent-scope")),
        1,
        digest("parent-ev")[:32],
        1,
    )
    child_key = d.DecisionKey(TENANT, ACME, digest("unit"), "edit", 1, digest("ch"))
    child_ref = d.RecordRef(child_key, "scope", digest("child-scope"))
    priv_key = d.DecisionKey(
        TENANT, ACME, digest("unit"), "production", 1, digest("priv")
    )
    priv_ref = d.RecordRef(priv_key, "scope", digest("priv-scope"))

    mismatches: list[tuple[str, str, bool, str, bool, str | None, str]] = []
    for src, issuer_role, same_actor, holder_role, has_parent in product(
        sources, roles, (False, True), roles, (False, True)
    ):
        issuer_actor = holder_actor if same_actor else other_actor
        origin = d.Provenance(
            cast(Any, src),
            SOURCE,
            digest("source"),
            issuer_actor,
            cast(Any, issuer_role),
            digest("run"),
        )
        parent = parent_ref if has_parent else None
        body = dataclasses.replace(
            SCOPE,
            actor=holder_actor,
            role=cast(Any, holder_role),
            lead=lead_actor,
            parent=parent,
        )
        if src in ("file", "recorder"):
            # Files and recorders cannot grant permissions; what a file or tool
            # says about permissions is an Observation(subject="source").
            expected_code: str | None = "decision_authority"
        elif has_parent != (src == "delegation"):
            expected_code = "decision_invalid"
        elif src == "person":
            allowed = issuer_role == "person" and (
                not same_actor or holder_role == "person"
            )
            expected_code = None if allowed else "decision_authority"
        elif src == "policy":
            allowed = issuer_role in ("person", "admin") and (
                not same_actor or issuer_role == holder_role == "person"
            )
            expected_code = None if allowed else "decision_authority"
        else:
            # Delegation with a parent: holder authority is checked in
            # DecisionStore._check, where the parent record is read.
            expected_code = None

        try:
            ev = d.Event(child_ref, digest("ev")[:32], 1, origin, body)
        except HarnessError as exc:
            if expected_code is None or exc.code != expected_code:
                mismatches.append(
                    (
                        src,
                        issuer_role,
                        same_actor,
                        holder_role,
                        has_parent,
                        expected_code,
                        exc.code,
                    )
                )
        else:
            if expected_code is not None:
                mismatches.append(
                    (
                        src,
                        issuer_role,
                        same_actor,
                        holder_role,
                        has_parent,
                        expected_code,
                        "allowed",
                    )
                )
            else:
                assert dm.decode(dm.encode(ev)) == ev

        # Also check privileged action ("production") for file and recorder sources.
        if src in ("file", "recorder"):
            priv_body = dataclasses.replace(body, allowed=("production",))
            with pytest.raises(HarnessError, match="decision_authority"):
                d.Event(priv_ref, digest("pev")[:32], 1, origin, priv_body)

    assert not mismatches, (
        f"{len(mismatches)} authority matrix mismatches, first 5: {mismatches[:5]}"
    )

    # End-to-end real-store check: valid person/policy roots (including a person
    # holding their own grant and an admin policy for another person) + lead
    # narrowing delegation work, wider delegation is refused, and file/recorder
    # statements about permissions still record as Observation(subject="source").
    s = store(tmp_path)
    last_root: d.VersionRef | None = None
    for src_name, issuer_role in (("person", "person"), ("policy", "admin")):
        root_origin = d.Provenance(
            cast(Any, src_name),
            SOURCE,
            digest(f"src-{src_name}"),
            digest(f"approver-{src_name}"),
            cast(Any, issuer_role),
            digest("run"),
        )
        lead_body = dataclasses.replace(
            SCOPE,
            actor=lead_actor,
            role="lead",
            lead=lead_actor,
            allowed=("edit", "read"),
        )
        root = s.append(
            event(f"root-{src_name}", body=lead_body, origin=root_origin),
            expected_revision=0,
        ).version
        last_root = root
        delegated_origin = d.Provenance(
            "delegation",
            SOURCE,
            digest("deleg"),
            lead_actor,
            "lead",
            digest("run"),
        )
        narrow_writer = dataclasses.replace(
            lead_body,
            actor=holder_actor,
            role="writer",
            allowed=("edit",),
            parent=root,
        )
        child = s.append(
            event(f"child-{src_name}", body=narrow_writer, origin=delegated_origin),
            expected_revision=0,
        ).version
        assert s.check_current(child).status == "current"
        wider = dataclasses.replace(narrow_writer, targets=(digest("other"),))
        with pytest.raises(HarnessError):
            s.append(
                event(f"wider-{src_name}", body=wider, origin=delegated_origin),
                expected_revision=0,
            )
    self_person = digest("self-person")
    for label, src_name, issuer_role, issuer_actor in (
        ("person-self-person", "person", "person", self_person),
        ("policy-person-self-person", "policy", "person", self_person),
        ("policy-admin-other-person", "policy", "admin", digest("other-admin")),
    ):
        person_body = dataclasses.replace(
            SCOPE,
            actor=self_person,
            role="person",
            lead=lead_actor,
            allowed=("edit", "read"),
        )
        person_origin = d.Provenance(
            cast(Any, src_name),
            SOURCE,
            digest(label),
            issuer_actor,
            cast(Any, issuer_role),
            digest("run"),
        )
        rec = s.append(
            event(label, body=person_body, origin=person_origin), expected_revision=0
        ).version
        assert s.check_current(rec).status == "current"
    assert last_root is not None
    for obs_src in ("file", "recorder"):
        obs_origin = d.Provenance(
            cast(Any, obs_src),
            SOURCE,
            digest(f"obs-{obs_src}"),
            digest(f"obs-actor-{obs_src}"),
            "recorder",
            digest("run"),
        )
        obs = s.append(
            event(
                f"obs-source-{obs_src}",
                body=dataclasses.replace(observation(last_root), subject="source"),
                origin=obs_origin,
            ),
            expected_revision=0,
        ).version
        assert s.check_current(obs).status == "current"
    assert not s.rebuild().gaps


_FORBIDDEN_GRANT_CASES = [
    # B-29: lead and writer issuing their own production grants.
    (
        "b29-lead-policy-prod",
        "production",
        ("production", "read"),
        "policy",
        "lead",
        True,
        "lead",
    ),
    (
        "b29-lead-person-prod",
        "production",
        ("production", "read"),
        "person",
        "person",
        True,
        "lead",
    ),
    (
        "b29-writer-policy-prod",
        "production",
        ("production", "read"),
        "policy",
        "writer",
        True,
        "writer",
    ),
    (
        "b29-writer-person-prod",
        "production",
        ("production", "read"),
        "person",
        "person",
        True,
        "writer",
    ),
    # B-30a and all lead actions: lead issuing its own grant.
    ("b30-lead-self-read", "read", ("read",), "policy", "lead", True, "lead"),
    ("b30-lead-self-plan", "plan", ("plan",), "policy", "lead", True, "lead"),
    ("b30-lead-self-send", "send", ("send",), "policy", "lead", True, "lead"),
    ("b30-lead-self-review", "review", ("review",), "policy", "lead", True, "lead"),
    ("b30-lead-self-approve", "approve", ("approve",), "policy", "lead", True, "lead"),
    (
        "b30-lead-self-approve-unit",
        "approve_unit",
        ("approve_unit",),
        "policy",
        "lead",
        True,
        "lead",
    ),
    ("b30-lead-self-publish", "publish", ("publish",), "policy", "lead", True, "lead"),
    ("b30-lead-self-release", "release", ("release",), "policy", "lead", True, "lead"),
    ("b30-lead-self-deploy", "deploy", ("deploy",), "policy", "lead", True, "lead"),
    ("b30-lead-self-assign", "assign", ("assign",), "policy", "lead", True, "lead"),
    # Lead giving a writer an unparented policy grant.
    (
        "lead-to-writer-policy-edit",
        "edit",
        ("edit",),
        "policy",
        "lead",
        False,
        "writer",
    ),
    (
        "lead-to-writer-policy-prod",
        "production",
        ("production", "read"),
        "policy",
        "lead",
        False,
        "writer",
    ),
    # B-37: an admin applying a policy cannot grant it to the same actor as person.
    (
        "b37-admin-policy-self-person",
        "read",
        ("read",),
        "policy",
        "admin",
        True,
        "person",
    ),
    # File and recorder sources cannot record a Scope grant at all.
    (
        "recorder-writer-self-edit",
        "edit",
        ("edit",),
        "recorder",
        "writer",
        True,
        "writer",
    ),
    (
        "recorder-recorder-writer-edit",
        "edit",
        ("edit",),
        "recorder",
        "recorder",
        False,
        "writer",
    ),
    (
        "file-writer-self-edit",
        "edit",
        ("edit",),
        "file",
        "writer",
        True,
        "writer",
    ),
    (
        "file-person-writer-edit",
        "edit",
        ("edit",),
        "file",
        "person",
        False,
        "writer",
    ),
]


@pytest.mark.parametrize(
    (
        "case_name",
        "action",
        "allowed",
        "origin_source",
        "origin_role",
        "self_actor",
        "holder_role",
    ),
    _FORBIDDEN_GRANT_CASES,
    ids=[row[0] for row in _FORBIDDEN_GRANT_CASES],
)
def test_forbidden_grants_cannot_be_recorded(
    tmp_path: Path,
    case_name: str,
    action: d.Action,
    allowed: tuple[d.Action, ...],
    origin_source: Literal["person", "policy", "file", "recorder"],
    origin_role: d.Role,
    self_actor: bool,
    holder_role: d.Role,
) -> None:
    lead = digest("lead-actor")
    holder = lead if holder_role == "lead" else digest("writer-actor")
    issuer = holder if self_actor else lead

    s = store(tmp_path)
    good_origin = d.Provenance(
        "person", SOURCE, digest("good"), digest("owner"), "person", digest("run")
    )
    base = s.append(event("base", origin=good_origin), expected_revision=0).version
    assert s.check_current(base).status == "current"

    key = d.DecisionKey(TENANT, ACME, digest("unit"), action, 1, digest(case_name))
    ref = d.RecordRef(key, "scope", digest(case_name))
    bad_body = dataclasses.replace(
        SCOPE, actor=holder, role=holder_role, lead=lead, allowed=allowed
    )
    bad_origin = d.Provenance(
        origin_source, SOURCE, digest("source"), issuer, origin_role, digest("run")
    )
    with pytest.raises(HarnessError, match="decision_authority"):
        ev = d.Event(ref, digest(f"id-{case_name}")[:32], 1, bad_origin, bad_body)
        s.append(ev, expected_revision=0)
    assert s.read(ref).status == "missing"


@pytest.mark.parametrize(
    (
        "case_name",
        "action",
        "allowed",
        "origin_source",
        "origin_role",
        "self_actor",
        "holder_role",
    ),
    _FORBIDDEN_GRANT_CASES,
    ids=[row[0] for row in _FORBIDDEN_GRANT_CASES],
)
def test_forbidden_grants_do_not_survive_rebuild(
    tmp_path: Path,
    case_name: str,
    action: d.Action,
    allowed: tuple[d.Action, ...],
    origin_source: Literal["person", "policy", "file", "recorder"],
    origin_role: d.Role,
    self_actor: bool,
    holder_role: d.Role,
) -> None:
    lead = digest("lead-actor")
    holder = lead if holder_role == "lead" else digest("writer-actor")
    issuer = holder if self_actor else lead

    s = store(tmp_path)
    good_origin = d.Provenance(
        "person", SOURCE, digest("good"), digest("owner"), "person", digest("run")
    )
    s.append(event("base", origin=good_origin), expected_revision=0)

    tampered_ver = _hand_write_scope_line(
        s,
        name=case_name,
        action=action,
        allowed=allowed,
        origin_source=origin_source,
        origin_role=origin_role,
        origin_actor=issuer,
        holder_role=holder_role,
        holder_actor=holder,
        lead=lead,
    )
    report = s.rebuild()
    assert "incomplete_history" in report.gaps
    assert report.through == 1
    assert s.read(tampered_ver.ref).status != "current"


@pytest.mark.parametrize("pending", [False, True], ids=("complete", "preparing"))
def test_hand_written_valid_grant_rebuilds_cleanly(
    tmp_path: Path, pending: bool
) -> None:
    """Calibrates _hand_write_scope_line so rebuild failures above prove Event.validate."""
    s = store(tmp_path)
    good_origin = d.Provenance(
        "person", SOURCE, digest("good"), digest("owner"), "person", digest("run")
    )
    s.append(event("base", origin=good_origin), expected_revision=0)
    valid_ver = _hand_write_scope_line(
        s,
        name="valid-policy",
        action="read",
        allowed=("read",),
        origin_source="policy",
        origin_role="admin",
        origin_actor=digest("admin-approver"),
        holder_role="lead",
        holder_actor=digest("lead-actor"),
        lead=digest("lead-actor"),
        pending=pending,
    )
    report = s.rebuild()
    assert not report.gaps and report.through == 2
    assert s.read(valid_ver.ref).status == "current"


def test_delegation_requires_parent_holder(tmp_path: Path) -> None:
    """Only the parent Scope's (actor, role) holder may pass a grant on."""
    roles: tuple[d.Role, ...] = get_args(d.Role)
    assert set(roles) == {
        "lead",
        "deputy",
        "writer",
        "reviewer",
        "watcher",
        "recorder",
        "person",
        "agent",
        "system",
        "reader",
        "admin",
    }

    owner = digest("owner")
    lead_actor = digest("lead-actor")
    writer_actor = digest("writer-actor")
    other_passer = digest("other-passer")
    target_a = digest("target-a")
    target_b = digest("target-b")

    s = store(tmp_path)
    root_origin = d.Provenance(
        "person", SOURCE, digest("person-root"), owner, "person", digest("run")
    )
    lead_body = dataclasses.replace(
        SCOPE,
        actor=lead_actor,
        role="lead",
        lead=lead_actor,
        allowed=("edit", "read"),
        targets=(target_a, target_b),
        conditions=(),
        exclusions=(),
    )
    root = s.append(
        event("lead-root", body=lead_body, origin=root_origin), expected_revision=0
    ).version

    # Hop 1: table over who passes on (holder, same actor in every other role,
    # another actor in the same role, another actor in every other role) and to
    # whom (itself as lead/writer, another actor as writer).
    hop1_mismatches: list[tuple[bool, str, str, bool, str]] = []
    for same_actor_as_parent, passer_role in product((True, False), roles):
        passer_actor = lead_actor if same_actor_as_parent else other_passer
        expected = same_actor_as_parent and passer_role == "lead"
        recipients: tuple[tuple[str, str, d.Role], ...] = (
            ("to-passer-lead", passer_actor, "lead"),
            ("to-passer-writer", passer_actor, "writer"),
            ("to-other-writer", writer_actor, "writer"),
        )
        for rec_label, rec_actor, rec_role in recipients:
            name = f"h1-{same_actor_as_parent}-{passer_role}-{rec_label}"
            child_body = dataclasses.replace(
                lead_body,
                actor=rec_actor,
                role=rec_role,
                allowed=("edit",),
                targets=(target_a, target_b),
                parent=root,
            )
            deleg_origin = d.Provenance(
                "delegation",
                SOURCE,
                digest("deleg-" + name),
                passer_actor,
                passer_role,
                digest("run"),
            )
            ev = event(name, body=child_body, origin=deleg_origin)
            try:
                receipt = s.append(ev, expected_revision=0)
            except HarnessError as exc:
                if expected or exc.code != "decision_authority":
                    hop1_mismatches.append(
                        (
                            same_actor_as_parent,
                            passer_role,
                            rec_label,
                            expected,
                            exc.code,
                        )
                    )
                assert s.read(ev.ref).status == "missing"
            else:
                if not expected:
                    hop1_mismatches.append(
                        (
                            same_actor_as_parent,
                            passer_role,
                            rec_label,
                            expected,
                            "allowed",
                        )
                    )
                else:
                    assert s.check_current(receipt.version).status == "current"

    assert not hop1_mismatches, (
        f"{len(hop1_mismatches)} hop-1 delegation mismatches, first 5: "
        f"{hop1_mismatches[:5]}"
    )


def test_delegation_chain_of_three_requires_each_holder(tmp_path: Path) -> None:
    """Through lead -> writer -> third party, only the writer may pass on its grant."""
    roles: tuple[d.Role, ...] = get_args(d.Role)
    owner = digest("owner")
    lead_actor = digest("lead-actor")
    writer_actor = digest("writer-actor")
    sub_writer = digest("sub-writer-actor")
    other_passer = digest("other-passer")
    target_a = digest("target-a")
    target_b = digest("target-b")

    s = store(tmp_path)
    root_origin = d.Provenance(
        "person", SOURCE, digest("person-root"), owner, "person", digest("run")
    )
    lead_body = dataclasses.replace(
        SCOPE,
        actor=lead_actor,
        role="lead",
        lead=lead_actor,
        allowed=("edit", "read"),
        targets=(target_a, target_b),
        conditions=(),
        exclusions=(),
    )
    root = s.append(
        event("lead-root", body=lead_body, origin=root_origin), expected_revision=0
    ).version

    # Hop 2 -> Hop 3: chain of three (lead -> writer -> whoever writer passes to).
    # Only (writer_actor, "writer") may delegate from writer_pin; neither the
    # original lead nor another actor nor the writer under another role may.
    writer_body = dataclasses.replace(
        lead_body,
        actor=writer_actor,
        role="writer",
        allowed=("edit",),
        targets=(target_a, target_b),
        parent=root,
    )
    writer_pin = s.append(
        event(
            "chain-hop2-writer",
            body=writer_body,
            origin=d.Provenance(
                "delegation",
                SOURCE,
                digest("deleg-hop2"),
                lead_actor,
                "lead",
                digest("run"),
            ),
        ),
        expected_revision=0,
    ).version

    hop3_mismatches: list[tuple[str, str, str, bool, str]] = []
    sub_writer_pin: d.VersionRef | None = None
    passer_actors: tuple[tuple[str, str], ...] = (
        ("holder", writer_actor),
        ("lead", lead_actor),
        ("other", other_passer),
    )
    for passer_label, passer_actor in passer_actors:
        for passer_role in roles:
            expected = passer_label == "holder" and passer_role == "writer"
            for rec_label, rec_actor in (
                ("to-passer", passer_actor),
                ("to-sub-writer", sub_writer),
            ):
                name = f"h3-{passer_label}-{passer_role}-{rec_label}"
                leaf_body = dataclasses.replace(
                    writer_body,
                    actor=rec_actor,
                    role="writer",
                    targets=(target_a,),
                    parent=writer_pin,
                )
                deleg_origin = d.Provenance(
                    "delegation",
                    SOURCE,
                    digest("deleg-" + name),
                    passer_actor,
                    passer_role,
                    digest("run"),
                )
                ev = event(name, body=leaf_body, origin=deleg_origin)
                try:
                    receipt = s.append(ev, expected_revision=0)
                except HarnessError as exc:
                    if expected or exc.code != "decision_authority":
                        hop3_mismatches.append(
                            (passer_label, passer_role, rec_label, expected, exc.code)
                        )
                    assert s.read(ev.ref).status == "missing"
                else:
                    if not expected:
                        hop3_mismatches.append(
                            (passer_label, passer_role, rec_label, expected, "allowed")
                        )
                    else:
                        assert s.check_current(receipt.version).status == "current"
                        if rec_label == "to-sub-writer":
                            sub_writer_pin = receipt.version

    assert not hop3_mismatches, (
        f"{len(hop3_mismatches)} hop-3 delegation mismatches, first 5: "
        f"{hop3_mismatches[:5]}"
    )
    assert sub_writer_pin is not None
    assert not s.rebuild().gaps
    assert s.check_current(writer_pin).status == "current"
    assert s.check_current(sub_writer_pin).status == "current"
    revoke(s, root)
    assert s.check_current(writer_pin).status == "invalidated"
    assert s.check_current(sub_writer_pin).status == "invalidated"


_FORGED_DELEGATION_CASES = [
    ("writer-steals-lead-self", 1, "writer", "writer", "writer"),
    ("reviewer-steals-lead-for-writer", 1, "reviewer", "reviewer", "writer"),
    ("recorder-steals-lead-for-writer", 1, "recorder", "recorder", "writer"),
    ("lead-wrong-role-for-writer", 1, "lead", "writer", "writer"),
    ("other-lead-for-writer", 1, "other", "lead", "writer"),
    ("lead-steals-writer-grant", 2, "lead", "lead", "sub-writer"),
]


@pytest.mark.parametrize(
    (
        "case_name",
        "forged_parent_hop",
        "passer_kind",
        "passer_role",
        "recipient_kind",
    ),
    _FORGED_DELEGATION_CASES,
    ids=[row[0] for row in _FORGED_DELEGATION_CASES],
)
def test_forged_delegation_and_children_do_not_survive_rebuild(
    tmp_path: Path,
    case_name: str,
    forged_parent_hop: int,
    passer_kind: str,
    passer_role: d.Role,
    recipient_kind: str,
) -> None:
    lead = digest("lead-actor")
    actors = {
        "lead": lead,
        "writer": digest("writer-actor"),
        "reviewer": digest("reviewer-actor"),
        "recorder": digest("recorder-actor"),
        "other": digest("other-actor"),
        "sub-writer": digest("sub-writer-actor"),
    }
    leaf_actor = digest("leaf-writer-actor")
    target = digest("target")

    s = store(tmp_path)
    root_origin = d.Provenance(
        "person", SOURCE, digest("good"), digest("owner"), "person", digest("run")
    )
    root_body = dataclasses.replace(
        SCOPE,
        actor=lead,
        role="lead",
        lead=lead,
        allowed=("edit", "read"),
        targets=(target,),
        conditions=(),
        exclusions=(),
    )
    root = s.append(
        event("lead-root", body=root_body, origin=root_origin), expected_revision=0
    ).version

    if forged_parent_hop == 1:
        parent_ver = root
        expected_through = 1
    else:
        assert forged_parent_hop == 2
        writer_body = dataclasses.replace(
            root_body,
            actor=actors["writer"],
            role="writer",
            allowed=("edit",),
            parent=root,
        )
        parent_ver = s.append(
            event(
                "valid-writer",
                body=writer_body,
                origin=d.Provenance(
                    "delegation",
                    SOURCE,
                    digest("valid-deleg"),
                    lead,
                    "lead",
                    digest("run"),
                ),
            ),
            expected_revision=0,
        ).version
        expected_through = 2

    recipient = actors[recipient_kind]
    forged = _hand_write_scope_line(
        s,
        name=f"forged-{case_name}",
        action="edit",
        allowed=("edit",),
        origin_source="delegation",
        origin_role=passer_role,
        origin_actor=actors[passer_kind],
        holder_role="writer",
        holder_actor=recipient,
        lead=lead,
        targets=(target,),
        parent=parent_ver,
    )
    # Child legitimately delegated by the forged grant's holder must also fail rebuild.
    child = _hand_write_scope_line(
        s,
        name=f"child-{case_name}",
        action="edit",
        allowed=("edit",),
        origin_source="delegation",
        origin_role="writer",
        origin_actor=recipient,
        holder_role="writer",
        holder_actor=leaf_actor,
        lead=lead,
        targets=(target,),
        parent=forged,
    )

    report = s.rebuild()
    assert "incomplete_history" in report.gaps
    assert report.through == expected_through
    assert s.read(forged.ref).status != "current"
    assert s.read(child.ref).status != "current"
    assert s.check_current(forged).status != "current"
    assert s.check_current(child).status != "current"


def test_hand_written_valid_delegation_chain_rebuilds_cleanly(tmp_path: Path) -> None:
    """Calibrates hand-written 2-hop delegation so forged-rebuild failures above prove _check."""
    lead = digest("lead-actor")
    writer = digest("writer-actor")
    sub_writer = digest("sub-writer-actor")
    target = digest("target")

    s = store(tmp_path)
    root_origin = d.Provenance(
        "person", SOURCE, digest("good"), digest("owner"), "person", digest("run")
    )
    root_body = dataclasses.replace(
        SCOPE,
        actor=lead,
        role="lead",
        lead=lead,
        allowed=("edit", "read"),
        targets=(target,),
        conditions=(),
        exclusions=(),
    )
    root = s.append(
        event("lead-root", body=root_body, origin=root_origin), expected_revision=0
    ).version
    mid = _hand_write_scope_line(
        s,
        name="valid-mid",
        action="edit",
        allowed=("edit",),
        origin_source="delegation",
        origin_role="lead",
        origin_actor=lead,
        holder_role="writer",
        holder_actor=writer,
        lead=lead,
        targets=(target,),
        parent=root,
    )
    leaf = _hand_write_scope_line(
        s,
        name="valid-leaf",
        action="edit",
        allowed=("edit",),
        origin_source="delegation",
        origin_role="writer",
        origin_actor=writer,
        holder_role="writer",
        holder_actor=sub_writer,
        lead=lead,
        targets=(target,),
        parent=mid,
    )
    report = s.rebuild()
    assert not report.gaps and report.through == 3
    assert s.check_current(mid).status == "current"
    assert s.check_current(leaf).status == "current"


_PARENT_MISMATCH_CASES: list[
    tuple[
        str,
        Literal["delegation", "person", "policy"],
        d.Role,
        str,
        d.Role,
        str,
        bool,
        d.Role,
        str,
    ]
] = [
    # Delegation without a parent: would bypass both root authority and holder checks.
    (
        "delegation-no-parent-writer",
        "delegation",
        "writer",
        "writer",
        "writer",
        "writer",
        False,
        "lead",
        "lead",
    ),
    (
        "delegation-no-parent-lead",
        "delegation",
        "lead",
        "lead",
        "lead",
        "lead",
        False,
        "lead",
        "lead",
    ),
    (
        "delegation-no-parent-person",
        "delegation",
        "person",
        "owner",
        "person",
        "owner",
        False,
        "person",
        "owner",
    ),
    # Person with a parent: root grants may never carry a parent pin.
    (
        "person-with-parent-person",
        "person",
        "person",
        "owner",
        "person",
        "other-person",
        True,
        "person",
        "owner",
    ),
    (
        "person-with-parent-writer",
        "person",
        "person",
        "owner",
        "writer",
        "writer",
        True,
        "lead",
        "lead",
    ),
    (
        "person-with-parent-lead",
        "person",
        "person",
        "owner",
        "lead",
        "lead",
        True,
        "lead",
        "lead",
    ),
    # Policy with a parent: root policy grants may never carry a parent pin.
    (
        "policy-with-parent-person",
        "policy",
        "person",
        "owner",
        "person",
        "other-person",
        True,
        "person",
        "owner",
    ),
    (
        "policy-with-parent-admin",
        "policy",
        "admin",
        "admin",
        "admin",
        "other-admin",
        True,
        "admin",
        "admin",
    ),
    (
        "policy-with-parent-writer",
        "policy",
        "admin",
        "admin",
        "writer",
        "writer",
        True,
        "lead",
        "lead",
    ),
    (
        "policy-with-parent-lead",
        "policy",
        "admin",
        "admin",
        "lead",
        "lead",
        True,
        "lead",
        "lead",
    ),
]


def _parent_mismatch_base(
    s: d.DecisionStore,
    *,
    base_role: d.Role,
    base_actor_key: str,
) -> tuple[d.VersionRef, dict[str, str], str]:
    lead = digest("lead-actor")
    actors = {
        "owner": digest("owner"),
        "other-person": digest("other-person"),
        "admin": digest("admin-actor"),
        "other-admin": digest("other-admin"),
        "lead": lead,
        "writer": digest("writer-actor"),
    }
    target = digest("target")
    base_origin = d.Provenance(
        "person", SOURCE, digest("good"), actors["owner"], "person", digest("run")
    )
    base_body = dataclasses.replace(
        SCOPE,
        actor=actors[base_actor_key],
        role=base_role,
        lead=lead,
        allowed=("edit", "read"),
        targets=(target,),
        conditions=(),
        exclusions=(),
    )
    base = s.append(
        event("base", body=base_body, origin=base_origin), expected_revision=0
    ).version
    return base, actors, target


@pytest.mark.parametrize(
    (
        "case_name",
        "origin_source",
        "origin_role",
        "origin_actor_key",
        "holder_role",
        "holder_actor_key",
        "with_parent",
        "base_role",
        "base_actor_key",
    ),
    _PARENT_MISMATCH_CASES,
    ids=[row[0] for row in _PARENT_MISMATCH_CASES],
)
def test_parent_source_mismatch_cannot_be_recorded(
    tmp_path: Path,
    case_name: str,
    origin_source: Literal["delegation", "person", "policy"],
    origin_role: d.Role,
    origin_actor_key: str,
    holder_role: d.Role,
    holder_actor_key: str,
    with_parent: bool,
    base_role: d.Role,
    base_actor_key: str,
) -> None:
    s = store(tmp_path)
    base, actors, target = _parent_mismatch_base(
        s, base_role=base_role, base_actor_key=base_actor_key
    )
    key = d.DecisionKey(TENANT, ACME, digest("unit"), "edit", 1, digest(case_name))
    ref = d.RecordRef(key, "scope", digest(case_name))
    bad_body = dataclasses.replace(
        SCOPE,
        actor=actors[holder_actor_key],
        role=holder_role,
        lead=actors["lead"],
        allowed=("edit",),
        targets=(target,),
        conditions=(),
        exclusions=(),
        parent=base if with_parent else None,
    )
    bad_origin = d.Provenance(
        origin_source,
        SOURCE,
        digest("src-" + case_name),
        actors[origin_actor_key],
        origin_role,
        digest("run"),
    )
    with pytest.raises(HarnessError, match="decision_invalid"):
        ev = d.Event(ref, digest(f"id-{case_name}")[:32], 1, bad_origin, bad_body)
        s.append(ev, expected_revision=0)
    assert s.read(ref).status == "missing"


@pytest.mark.parametrize(
    (
        "case_name",
        "origin_source",
        "origin_role",
        "origin_actor_key",
        "holder_role",
        "holder_actor_key",
        "with_parent",
        "base_role",
        "base_actor_key",
    ),
    _PARENT_MISMATCH_CASES,
    ids=[row[0] for row in _PARENT_MISMATCH_CASES],
)
def test_parent_source_mismatch_does_not_survive_rebuild(
    tmp_path: Path,
    case_name: str,
    origin_source: Literal["delegation", "person", "policy"],
    origin_role: d.Role,
    origin_actor_key: str,
    holder_role: d.Role,
    holder_actor_key: str,
    with_parent: bool,
    base_role: d.Role,
    base_actor_key: str,
) -> None:
    s = store(tmp_path)
    base, actors, target = _parent_mismatch_base(
        s, base_role=base_role, base_actor_key=base_actor_key
    )
    tampered = _hand_write_scope_line(
        s,
        name=case_name,
        action="edit",
        allowed=("edit",),
        origin_source=origin_source,
        origin_role=origin_role,
        origin_actor=actors[origin_actor_key],
        holder_role=holder_role,
        holder_actor=actors[holder_actor_key],
        lead=actors["lead"],
        targets=(target,),
        parent=base if with_parent else None,
    )
    report = s.rebuild()
    assert "incomplete_history" in report.gaps
    assert report.through == 1
    assert s.read(tampered.ref).status != "current"
    assert s.check_current(tampered).status != "current"
