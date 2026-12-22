"""One team input per typed version, preserving receipt and history identity."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_core import decisions
from harness_core.coordination import engine
from harness_core.coordination.store import Doc, Store, canonical, digest
from harness_core.coordination.view import View
from harness_core.errors import HarnessError

from .test_coordination_traversal import LEAD, OWNER, graph


def first_pin(store: Store) -> Doc:
    with store.open() as db:
        raw = db.execute("SELECT input_pins FROM tasks WHERE id='n1'").fetchone()[0]
        (pin,) = json.loads(raw)
        return pin


def test_new_references_are_ordered_once_and_request_identity_is_exact(
    tmp_path: Path,
) -> None:
    store, _ = graph(tmp_path, 1, "chain", pins=True)
    a = first_pin(store)
    b = {**a, "revision": 2}
    request: Doc = dict(
        op="work",
        request="new",
        id="new",
        owner=OWNER,
        generation=1,
        objective="Inspect",
        done_when="Checked",
        pins=[b, a, a, b],
    )
    before = digest(request)
    pos = engine.execute(store, LEAD, request)["position"]
    assert digest(request) == before
    assert engine.execute(store, LEAD, request)["replayed"]
    with pytest.raises(HarnessError, match="team_request_reused"):
        engine.execute(store, LEAD, {**request, "pins": [b, a]})
    with store.open() as db:
        raw, detail, fp = db.execute(
            "SELECT input_pins,detail,digest FROM tasks JOIN events ON events.seq=tasks.seq WHERE tasks.id='new'"
        ).fetchone()
        assert fp == before
        assert json.loads(raw) == json.loads(detail)["pins"] == [b, a]
    amend: Doc = dict(
        op="correct",
        generation=1,
        version=pos,
        request="change",
        id="new",
        reason="Fresh inputs",
        pins=[a, b, a],
    )
    engine.execute(store, LEAD, amend)
    assert engine.execute(store, LEAD, amend)["replayed"]
    with store.open() as db:
        raw, detail = db.execute(
            "SELECT input_pins,detail FROM tasks JOIN events ON events.seq=tasks.seq WHERE tasks.id='new'"
        ).fetchone()
        assert json.loads(raw) == json.loads(detail)["pins"] == [a, b]


@pytest.mark.parametrize("size", [1, 1000])
def test_old_repeats_are_decoded_once_and_revocation_reaches_every_child(
    tmp_path: Path, size: int
) -> None:
    store, revoke = graph(tmp_path, 4, "diamond", pins=True)
    pin = first_pin(store)
    legacy = canonical([pin] * size)
    with store.open(write=True) as db:
        db.execute("UPDATE tasks SET input_pins=? WHERE id IN ('n1','n2')", (legacy,))
    with (
        store.open() as db,
        patch.object(
            decisions.VersionRef, "from_dict", wraps=decisions.VersionRef.from_dict
        ) as decode,
    ):
        assert View(store, db, OWNER).one("n4")["status"] == "verified"
        assert decode.call_count == 1
    revoke()
    with store.open() as db:
        row = View(store, db, OWNER).one("n4")
        assert row["stale_evidence"] and row["status"] == "evidence_changed"
        assert (
            db.execute("SELECT input_pins FROM tasks WHERE id='n1'").fetchone()[0]
            == legacy
        )


@pytest.mark.parametrize("bad", ["null", "{}", "[null]", "[", '"[]"'])
def test_malformed_old_references_never_disappear(tmp_path: Path, bad: str) -> None:
    store, _ = graph(tmp_path, 1, "chain", pins=True)
    with store.open(write=True) as db:
        db.execute("UPDATE tasks SET input_pins=?", (bad,))
    with (
        store.open() as db,
        pytest.raises(HarnessError, match="team_pins|decision_invalid"),
    ):
        View(store, db, LEAD).one("n1")


def test_distinct_versions_are_never_capped_or_coalesced_by_family(
    tmp_path: Path,
) -> None:
    store, _ = graph(tmp_path, 1, "chain", pins=True)
    pin = first_pin(store)
    versions = [{**pin, "revision": i + 1} for i in range(1000)]
    with store.open(write=True) as db:
        db.execute("UPDATE tasks SET input_pins=?", (canonical(versions),))
    with (
        store.open() as db,
        patch.object(
            decisions.DecisionStore,
            "check_many",
            autospec=True,
            side_effect=decisions.DecisionStore.check_many,
        ) as check,
    ):
        assert View(store, db, LEAD).one("n1")["stale_evidence"]
        check.assert_called_once()
        assert {ref.revision for ref in check.call_args.args[1]} == set(range(1, 1001))


def test_duplicate_list_still_validates_scope_and_rolls_back(tmp_path: Path) -> None:
    store, _ = graph(tmp_path, 1, "chain", pins=True)
    pin = first_pin(store)
    other = json.loads(canonical(pin))
    other["ref"]["key"]["tenant"] = digest("different")
    request: Doc = dict(
        op="work",
        request="bad",
        id="new",
        owner=OWNER,
        generation=1,
        objective="Inspect",
        done_when="Checked",
        pins=[pin, pin, other],
    )
    with pytest.raises(HarnessError, match="team_pins"):
        engine.execute(store, LEAD, request)
    with store.open() as db:
        assert not db.execute("SELECT 1 FROM events WHERE request='bad'").fetchone()
        assert not db.execute("SELECT 1 FROM tasks WHERE id='new'").fetchone()
