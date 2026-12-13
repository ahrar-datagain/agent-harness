"""Model-based differential tests, 31-row specification table, and cost checks for 4B carry.

================================================================================
ALWAYS-RUN CORE VS WIDE SWEEP (Condition 4)
================================================================================
- Always-run core (`uv run --offline --no-sync pytest
  packages/harness-core/tests/checks/test_carry_model.py`):
  AST oracle-independence guard, named Recheck 1 (D-19..D-23) cases, all 31
  named rows of `MAP_CARRY.md §2`, the always-run core generator (all 6 N = 1
  core sequences + 10 key N = 2 compact & explicit/reversed transitions), and
  the core cost check (1, 2, 20, and 20 + 20 unrelated links).
- Wide sweep (one solo command:
  `PYTHONPATH=packages/harness-core uv run --offline --no-sync python -m
  tests.checks.test_carry_model`):
  Runs the full exhaustive N = 1..3 generator (all 6 + 36 + 216 = 258 compact
  sequences + all 144 explicit/reversed adjacent-same-family representations on
  the identical SQLite histories = 402 differential comparisons), all 34
  extended fault sequences across N = 1..3, and the full measured cost benchmark
  at 1, 2, 20, 20 + 1,000 unrelated, 1,000 links, and 1 compact link spanning
  1,000 renewals.

================================================================================
WHERE THIS GENERATOR ENDS (MAP_CARRY.md §6C)
================================================================================
A green run of this file (core + wide sweep) proves agreement between
`challenges.check_challenges` and the independent plain-event oracle
(`carry_reference.reference_carry`, or any caller-supplied oracle via
`run_core_sweep(..., oracle=...)` / `run_wide_sweep(..., oracle=...)`) over the
real local SQLite `DecisionStore` for:
  - all 31 data-state rows of `MAP_CARRY.md §2`,
  - all Recheck 1 (D-19..D-25) and earlier-round (C-03..D-13) named histories,
  - all 258 sequences of length 1..3 over the 6-symbol core alphabet (compact,
    explicit, and reversed link order) plus all 34 extended fault sequences,
  - real measured cost at 1, 2, 20, and 1,000 links (and 1 compact link over
    1,000 renewals).

It does NOT reach:
  1. Future live `Link` producers or CLI/daemon adapters (none exist yet; the
     tests prove `check_challenges` given authenticated receiver inputs).
  2. Multi-process concurrent writer races during `check_challenges` (sequential
     history construction; store CAS races live in `tests/decisions/`).
  3. Unrequested interior rows shadowed in bounded compact store reads
     (`decisions/contract.py:227-230`), e.g. an unlinked interior row attached
     to an unrelated withdrawn grant family or silent on-disk tampering of a
     shadowed row — detected by `store.verify()` or explicit links.
  4. Topologies beyond the exhaustive `N <= 3` horizon or arbitrary multi-pin
     DAGs (covered selectively by targeted `N = 20` / `N = 1,000` and explicit
     multi-pin graph cases, not full enumeration).
  5. Host, OS, filesystem, power-cut, network-mount, or hardware-clock faults
     outside local SQLite + `ManualClock`.
================================================================================
"""

from __future__ import annotations

import ast
import itertools
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, Protocol
from unittest.mock import patch

import pytest

from harness_core import clock, files
from harness_core import decisions as d
from harness_core.checks import challenges, premise
from harness_core.checks.challenges import Evidence, Link, Reread
from harness_core.decisions import database, model

from ..decisions.test_store import sql_work
from . import carry_reference as ref
from . import test_claims as claims_fixture
from . import test_intake as primary
from .test_intake import digest
from .test_journey import skip_fixture_sync

type VerdictTuple = tuple[str, str | None, str | None]


class CarryOracle(Protocol):
    def __call__(
        self,
        events: Sequence[ref.StoredEvent],
        sources: Sequence[tuple[d.VersionRef, d.VersionRef]],
        effect: d.VersionRef,
        links: Sequence[ref.CarryLink],
        live_scope: d.VersionRef,
        now_ns: int,
        *,
        gaps: Mapping[d.VersionRef, d.GapReason] | None = None,
        unproved: set[d.VersionRef] | frozenset[d.VersionRef] = frozenset(),
    ) -> ref.ReferenceVerdict: ...


def _changed_body(
    record: d.Observation | d.PremiseCheckpoint,
    parent: d.VersionRef,
    label: str,
) -> d.Observation | d.PremiseCheckpoint:
    if isinstance(record, d.PremiseCheckpoint):
        return replace(
            record,
            parent=parent,
            premise=f"Contradicting premise recorded at {label}.",
            actual=digest(f"contradicting-answer-{label}"),
        )
    if record.subject == "evidence":
        return replace(
            record,
            parent=parent,
            coverage=replace(
                record.coverage, result=digest(f"contradicting-probe-{label}")
            ),
        )
    return replace(
        record,
        parent=parent,
        coverage=replace(
            record.coverage, result=digest(f"contradicting-effect-{label}")
        ),
    )


def _slot_body(
    record: d.Observation,
    parent: d.VersionRef,
    phase: Literal["unresolved", "reserved", "unmeasured"],
) -> d.Observation:
    if phase == "unmeasured":
        return replace(
            record,
            parent=parent,
            outcome=d.ObservationStatus.UNMEASURED,
            coverage=d.Coverage(1, 0, record.coverage.inventory, None),
            gaps=("unmeasured",),
        )
    if phase == "unresolved":
        return replace(
            record,
            parent=parent,
            subject="assignment",
            assignment=d.Assignment("writer", "unresolved", digest("destination")),
            outcome=d.ObservationStatus.FAILED,
            coverage=d.Coverage(1, 0),
            gaps=("failed",),
        )
    return replace(
        record,
        parent=parent,
        subject="assignment",
        assignment=d.Assignment("writer", "reserved", digest("destination")),
        outcome=d.ObservationStatus.OK,
        coverage=d.Coverage(1, 1, record.coverage.inventory, record.coverage.result),
        gaps=(),
    )


def test_carry_reference_imports_nothing_from_challenges_or_pinfate() -> None:
    """Confirm at a glance that carry_reference.py is independent of challenges & PinFate."""
    path = Path(ref.__file__)
    source = path.read_text()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "challenges" not in alias.name, alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert "challenges" not in mod, mod
            for alias in node.names:
                assert "challenges" not in alias.name, alias.name
        elif isinstance(node, ast.Name):
            assert node.id != "PinFate"
        elif isinstance(node, ast.Attribute):
            assert node.attr not in ("fate", "PinFate")


@dataclass
class _BuiltCase:
    db: d.DecisionStore
    events: list[ref.StoredEvent]
    step: challenges.Exchange
    call: claims_fixture.Call
    sources_pins: tuple[tuple[d.VersionRef, d.VersionRef], ...]
    effect: d.VersionRef
    live_scope: d.VersionRef
    ref_links: tuple[ref.CarryLink, ...]
    now_ns: int
    target_original: d.VersionRef
    target_scope: d.VersionRef
    interior_pins: list[d.VersionRef]
    explicit_links: tuple[Link, ...]
    partial_links: tuple[Link, ...]

    def with_links(self, new_links: tuple[Link, ...]) -> _BuiltCase:
        return replace(
            self,
            step=replace(self.step, links=new_links),
            ref_links=tuple(
                ref.CarryLink(lnk.current, lnk.original, lnk.body, lnk.run)
                for lnk in new_links
            ),
        )


def _run_both(
    built: _BuiltCase,
    *,
    oracle: CarryOracle = ref.reference_carry,
    gaps: dict[d.VersionRef, d.GapReason] | None = None,
    unproved: set[d.VersionRef] | None = None,
    check_many_patch: Callable[..., tuple[d.View, ...]] | None = None,
) -> tuple[VerdictTuple, VerdictTuple]:
    """Run public challenges.check_challenges and an independent oracle side by side."""
    call = built.call
    step = built.step
    if check_many_patch is not None:
        with patch.object(built.db, "check_many", side_effect=check_many_patch):
            actual = challenges.check_challenges(
                call.db,
                step,
                grant_verifier=call.grants,
                rules=call.receiver.rules,
                resolver=call.resolve,
                verifier=call,
                presence=primary.presence(),
                verify=lambda observed: observed == step,
            )
    else:
        actual = challenges.check_challenges(
            call.db,
            step,
            grant_verifier=call.grants,
            rules=call.receiver.rules,
            resolver=call.resolve,
            verifier=call,
            presence=primary.presence(),
            verify=lambda observed: observed == step,
        )
    expected = oracle(
        built.events,
        built.sources_pins,
        built.effect,
        built.ref_links,
        built.live_scope,
        built.now_ns,
        gaps=gaps,
        unproved=frozenset(unproved) if unproved else frozenset(),
    )
    return (
        (actual.verdict, actual.reason, actual.remedy),
        (expected.verdict, expected.reason, expected.remedy),
    )


class _StorePool:
    """Reusable real SQLite DecisionStore isolating each case by unique family prefix.

    Avoids recreating SQLite databases and fixture scaffolding per sequence while
    exercising real DecisionStore.append, check_many, claims.check_claims, and
    challenges.check_challenges on every single case.
    """

    def __init__(self, root: Path, *, action: d.Action = "edit") -> None:
        self.root = root
        self.tenant_project = digest("acme")
        self.action: d.Action = action
        self.db = primary.store(root, self.tenant_project)
        assert isinstance(self.db.clock, clock.ManualClock)
        self.clock = self.db.clock
        self.events: list[ref.StoredEvent] = []
        self.sequences: dict[d.Family, int] = {}
        self.case_counter = 0
        self.base_scope = replace(primary.SCOPE, allowed=(action,))
        self.owner_origin = replace(primary.ORIGIN, actor=digest("owner"))
        self.lead_scope = replace(self.base_scope, actor=primary.LEAD, role="lead")
        self.delegation = replace(
            primary.ORIGIN, source="delegation", actor=primary.LEAD, role="lead"
        )
        self.op_context: claims_fixture.Trial | None = None

    def _next_seq(self, family: d.Family, proposed: int) -> int:
        seq = max(proposed, self.sequences.get(family, 0) + 1)
        self.sequences[family] = seq
        return seq

    def append(
        self,
        name: str,
        record: d.Record,
        *,
        generation: int,
        previous_pin: d.VersionRef | None = None,
        provenance: d.Provenance | None = None,
        run_id: str | None = None,
        action: d.Action | None = None,
    ) -> d.VersionRef:
        act = action if action is not None else self.action
        key = d.DecisionKey(
            primary.TENANT,
            self.tenant_project,
            primary.UNIT,
            act,
            generation,
            digest(f"{name}/{generation}/{len(self.events)}"),
        )
        record_id = previous_pin.ref.record_id if previous_pin else digest(name)
        ref_id = d.RecordRef(key, record.kind, record_id)
        seq = self._next_seq(
            ref_id.family,
            previous_pin.revision + 1 if previous_pin is not None else 1,
        )
        base_prov = primary.ORIGIN if isinstance(record, d.Scope) else primary.RECORDER
        prov = provenance if provenance is not None else base_prov
        if run_id is not None:
            prov = replace(prov, run=run_id)
        ev = d.Event(ref_id, key.input_digest[:32], seq, prov, record)
        ver = self.db.append(
            ev, expected_revision=previous_pin.revision if previous_pin else 0
        ).version
        self.events.append(ref.StoredEvent(ver, ev))
        return ver

    def invalidate(
        self,
        target: d.VersionRef,
        reason: str,
        *,
        provenance: d.Provenance,
        tag: str,
    ) -> d.VersionRef:
        seq = self._next_seq(target.ref.family, target.revision + 1)
        eid = digest(f"inv-{tag}-{target.position}-{seq}")[:32]
        ver = self.db.invalidate(
            target.ref,
            reason,
            expected_revision=target.revision,
            event_id=eid,
            sequence=seq,
            provenance=provenance,
        ).version
        w_ev = d.Event(target.ref, eid, seq, provenance, model.Withdrawal(reason))
        self.events.append(ref.StoredEvent(ver, w_ev))
        return ver

    def build(
        self,
        *,
        which: Literal["probe", "answer", "effect", "revised-answer"] = "probe",
        steps: tuple[str, ...] = ("repeat",),
        explicit: bool = False,
        partial_coalesce: bool = False,
        reverse_links: bool = False,
        change_run: bool = False,
        omit_mid_link: bool = False,
        recorder_field: Literal["actor", "source_id", "source_digest"] = "source_id",
        grant_mode: Literal[
            "normal",
            "active",
            "withdrawn",
            "explicit_expired",
            "explicit_superseded",
            "delegated_withdrawn",
            "mid_grant_withdrawn",
        ] = "normal",
        reenter_family: bool = False,
        shared_mode: Literal["", "intermediate", "direct"] = "",
        same_probe_results: bool = False,
        malformed: Literal[
            "", "dup-live", "dup-mid", "dangling", "self-live", "self-hist"
        ] = "",
        unrelated_records: int = 0,
        d13_verdict: Literal["REFUTED", "UNPROVEN"] = "REFUTED",
        d13_action: Literal["hold", "withdraw", "revise"] = "hold",
    ) -> _BuiltCase:
        """Build one isolated formal acceptance Exchange inside this real SQLite store."""
        self.case_counter += 1
        cid = f"c{self.case_counter}"
        case_event_start = len(self.events)
        generation = 1
        scope_idx = 0
        step_clock = self.clock.now_ns()
        run = digest(f"{cid}-run-0") if change_run else primary.RUN

        def make_scope(
            *,
            previous_pin: d.VersionRef | None = None,
            expire_after: bool = True,
            parent_pin: d.VersionRef | None = None,
            prov: d.Provenance | None = None,
            run_override: str | None = None,
        ) -> tuple[d.VersionRef, int | None]:
            nonlocal generation, scope_idx
            scope_idx += 1
            if previous_pin is not None:
                generation += 1
            expiry = step_clock + 10**9 if expire_after else None
            body = replace(
                self.base_scope,
                expires=clock.utc_stamp(expiry)
                if expiry is not None
                else clock.utc_stamp(10**16),
                parent=parent_pin,
            )
            origin = prov or (self.delegation if parent_pin is not None else None)
            pin = self.append(
                f"{cid}-scope-{scope_idx}",
                body,
                generation=generation,
                previous_pin=previous_pin,
                provenance=origin,
                run_id=run_override if run_override is not None else run,
            )
            return pin, expiry

        def advance_scope(
            cur_scope: d.VersionRef,
            cur_expiry: int | None,
            *,
            fresh_family: bool,
            next_run: str | None = None,
            fault: str = "",
            root_grant: d.VersionRef | None = None,
        ) -> tuple[d.VersionRef, int | None, d.VersionRef | None]:
            nonlocal generation, run, step_clock
            if next_run is not None:
                run = next_run
            if fault == "delegated_withdrawn":
                assert root_grant is not None
                inv = self.invalidate(
                    root_grant,
                    "revoked",
                    provenance=self.owner_origin,
                    tag=f"{cid}-del-root",
                )
                generation += 1
                root_grant = self.append(
                    f"{cid}-del-root-reissue",
                    self.lead_scope,
                    generation=generation,
                    previous_pin=inv,
                    provenance=self.owner_origin,
                )
                assert cur_expiry is not None
                step_clock = cur_expiry
                self.clock.set(step_clock)
                sc, exp = make_scope(previous_pin=None, expire_after=True)
                return sc, exp, root_grant
            if fault in ("withdrawn", "explicit_expired", "explicit_superseded"):
                w_reason = (
                    "revoked"
                    if fault == "withdrawn"
                    else "expired"
                    if fault == "explicit_expired"
                    else "superseded"
                )
                inv = self.invalidate(
                    cur_scope,
                    w_reason,
                    provenance=primary.ORIGIN,
                    tag=f"{cid}-sc-{fault}",
                )
                sc, exp = make_scope(previous_pin=inv, expire_after=True)
                return sc, exp, root_grant
            if fresh_family:
                if fault != "active":
                    assert cur_expiry is not None
                    step_clock = cur_expiry
                    self.clock.set(step_clock)
                sc, exp = make_scope(previous_pin=None, expire_after=True)
                return sc, exp, root_grant
            sc, exp = make_scope(previous_pin=cur_scope, expire_after=True)
            return sc, exp, root_grant

        root_grant: d.VersionRef | None = None
        if grant_mode == "delegated_withdrawn":
            root_grant = self.append(
                f"{cid}-root-lead",
                self.lead_scope,
                generation=generation,
                provenance=self.owner_origin,
                run_id=run,
            )
            parent, parent_expiry = make_scope(expire_after=True, parent_pin=root_grant)
        else:
            parent, parent_expiry = make_scope(expire_after=True)

        for u_idx in range(unrelated_records):
            self.append(
                f"{cid}-unrel-{u_idx}",
                primary.observation(parent, "read"),
                generation=generation,
                run_id=run,
            )

        sentences = (
            "The caller holds the lock through the write.",
            "The destination belongs to the selected scope.",
            "The reader verifies the whole artifact.",
        )
        carried: list[Link] = []
        carried_explicit: list[Link] = []
        carried_partial: list[Link] = []
        decisions: list[d.VersionRef] = []
        observed: list[Evidence] = []
        previous: d.VersionRef | None = None
        previous_body: d.PremiseCheckpoint | None = None
        previous_run: str | None = None
        target_original: d.VersionRef | None = None
        target_scope = parent
        interior_pins: list[d.VersionRef] = []
        # For shared_mode (D-20), make questions 0 and 1 share expected/observed digests.
        share_digests = bool(shared_mode) or same_probe_results
        q_expected = [
            digest(f"{cid}-expected-{0 if share_digests and i == 1 else i}")
            for i in range(3)
        ]
        q_actual = [
            digest(f"{cid}-observed-{0 if share_digests and i == 1 else i}")
            for i in range(3)
        ]

        def apply_steps(
            tag: str,
            start_pins: list[d.VersionRef],
            target_index: int,
        ) -> list[d.VersionRef]:
            nonlocal parent, parent_expiry, root_grant, run
            pins_now = list(start_pins)
            orig_bodies: list[d.Observation | d.PremiseCheckpoint] = []
            for p in pins_now:
                rec = self.db.check_current(p).record
                assert isinstance(rec, d.Observation | d.PremiseCheckpoint)
                orig_bodies.append(rec)
            # Track per-pin family segment anchor (for compact) and every revision (for explicit).
            seg_start = list(pins_now)
            seg_body = list(orig_bodies)
            seg_run = [run for _ in pins_now]
            # Explicit list of (pin, body, run) in current family segment for each pin.
            seg_nodes: list[
                list[tuple[d.VersionRef, d.Observation | d.PremiseCheckpoint, str]]
            ] = [
                [(pins_now[idx], orig_bodies[idx], run)] for idx in range(len(pins_now))
            ]
            # Track active recorder provenance per pin (for D-19 cross_bad_rec -> repeat).
            pin_prov: list[d.Provenance] = [
                replace(primary.RECORDER, run=run) for _ in pins_now
            ]
            first_family_pin = pins_now[target_index]
            deferred_old: list[
                tuple[d.VersionRef, d.Observation | d.PremiseCheckpoint, str]
            ] = []
            active_indices = (
                [target_index] if omit_mid_link else list(range(len(pins_now)))
            )

            def flush_segment(idx: int) -> None:
                nodes = seg_nodes[idx]
                if len(nodes) <= 1:
                    return
                for a, b in zip(nodes, nodes[1:]):
                    carried_explicit.append(Link(b[0], a[0], a[1], a[2]))
                if len(nodes) >= 4:
                    carried_partial.append(
                        Link(nodes[1][0], nodes[0][0], nodes[0][1], nodes[0][2])
                    )
                    carried_partial.append(
                        Link(nodes[-1][0], nodes[1][0], nodes[1][1], nodes[1][2])
                    )
                else:
                    carried_partial.append(
                        Link(nodes[-1][0], seg_start[idx], seg_body[idx], seg_run[idx])
                    )
                if explicit:
                    for a, b in zip(nodes, nodes[1:]):
                        carried.append(Link(b[0], a[0], a[1], a[2]))
                elif partial_coalesce and len(nodes) >= 4:
                    # Emit explicit first step (0->1) plus coalesced tail (1->end).
                    carried.append(
                        Link(nodes[1][0], nodes[0][0], nodes[0][1], nodes[0][2])
                    )
                    carried.append(
                        Link(nodes[-1][0], nodes[1][0], nodes[1][1], nodes[1][2])
                    )
                else:
                    carried.append(
                        Link(nodes[-1][0], seg_start[idx], seg_body[idx], seg_run[idx])
                    )

            for s_idx, step_kind in enumerate(steps):
                is_last = s_idx == len(steps) - 1
                next_run = (
                    primary.RUN
                    if change_run and is_last
                    else digest(f"{cid}-run-{s_idx + 1}")
                    if change_run
                    else None
                )
                step_grant_fault = (
                    grant_mode
                    if (
                        grant_mode
                        in (
                            "active",
                            "withdrawn",
                            "explicit_expired",
                            "explicit_superseded",
                            "delegated_withdrawn",
                        )
                        and s_idx == 0
                    )
                    or (grant_mode == "mid_grant_withdrawn" and s_idx == 1)
                    else ""
                )

                if step_kind in (
                    "cross",
                    "cross_same_grant",
                    "cross_bad_rec",
                    "cross_restore_rec",
                    "touch_old",
                    "fail_old",
                    "withdraw_old",
                    "new_time",
                ):
                    prev_pins = list(pins_now)
                    prev_bodies = [replace(b, parent=parent) for b in orig_bodies]
                    prev_run = run
                    if step_kind != "cross_same_grant":
                        parent, parent_expiry, root_grant = advance_scope(
                            parent,
                            parent_expiry,
                            fresh_family=step_grant_fault
                            not in (
                                "withdrawn",
                                "explicit_expired",
                                "explicit_superseded",
                            ),
                            next_run=next_run,
                            fault=step_grant_fault,
                            root_grant=root_grant,
                        )
                    elif next_run is not None:
                        run = next_run

                    for idx in active_indices:
                        old_pin = prev_pins[idx]
                        if not (idx == target_index and omit_mid_link and not is_last):
                            flush_segment(idx)
                        cur_body = replace(orig_bodies[idx], parent=parent)
                        if (
                            idx == target_index
                            and step_kind == "new_time"
                            and isinstance(cur_body, d.Observation)
                        ):
                            cur_body = replace(
                                cur_body,
                                observed_at=clock.utc_stamp(1_000_000_000),
                            )
                        cur_prov = replace(pin_prov[idx], run=run)
                        if idx == target_index and step_kind == "cross_bad_rec":
                            cur_prov = replace(
                                cur_prov,
                                **{
                                    recorder_field: digest(
                                        f"{cid}-other-{recorder_field}-{s_idx}"
                                    )
                                },
                            )
                            pin_prov[idx] = cur_prov
                        elif idx == target_index and step_kind == "cross_restore_rec":
                            cur_prov = replace(primary.RECORDER, run=run)
                            pin_prov[idx] = cur_prov
                        new_pin = self.append(
                            f"{cid}-{tag}-s{s_idx}-p{idx}",
                            cur_body,
                            generation=generation,
                            provenance=cur_prov,
                        )
                        pins_now[idx] = new_pin
                        if idx == target_index and omit_mid_link and not is_last:
                            continue
                        cross_link = Link(new_pin, old_pin, prev_bodies[idx], prev_run)
                        carried.append(cross_link)
                        carried_explicit.append(cross_link)
                        carried_partial.append(cross_link)
                        seg_start[idx] = new_pin
                        seg_body[idx] = cur_body
                        seg_run[idx] = run
                        seg_nodes[idx] = [(new_pin, cur_body, run)]

                    if step_kind in ("touch_old", "fail_old", "withdraw_old"):
                        deferred_old.append(
                            (
                                prev_pins[target_index],
                                orig_bodies[target_index],
                                step_kind,
                            )
                        )

                elif step_kind == "repeat":
                    parent, parent_expiry, root_grant = advance_scope(
                        parent,
                        parent_expiry,
                        fresh_family=False,
                        next_run=next_run,
                        fault=step_grant_fault,
                        root_grant=root_grant,
                    )
                    for idx in active_indices:
                        cur_body = replace(orig_bodies[idx], parent=parent)
                        cur_prov = replace(pin_prov[idx], run=run)
                        new_pin = self.append(
                            f"{cid}-{tag}-s{s_idx}-rep-{idx}",
                            cur_body,
                            generation=generation,
                            previous_pin=pins_now[idx],
                            provenance=cur_prov,
                        )
                        if idx == target_index and not is_last:
                            interior_pins.append(new_pin)
                        pins_now[idx] = new_pin
                        seg_nodes[idx].append((new_pin, cur_body, run))

                elif step_kind in (
                    "same_scope_released",
                    "same_scope_fail",
                ):
                    # Intervening withdrawn-cause or failed record reissued under the SAME live scope.
                    for idx in active_indices:
                        if idx != target_index:
                            continue
                        ob = orig_bodies[idx]
                        if step_kind == "same_scope_released":
                            assert isinstance(ob, d.Observation)
                            bad_body: d.Observation | d.PremiseCheckpoint = replace(
                                ob,
                                parent=parent,
                                subject="assignment",
                                assignment=d.Assignment(
                                    "writer", "released", digest("destination")
                                ),
                                outcome=d.ObservationStatus.OK,
                                coverage=d.Coverage(
                                    1, 1, ob.coverage.inventory, ob.coverage.result
                                ),
                                gaps=(),
                            )
                        else:
                            bad_body = (
                                replace(
                                    ob,
                                    parent=parent,
                                    outcome=d.ObservationStatus.FAILED,
                                    gaps=("failed",),
                                )
                                if isinstance(ob, d.Observation)
                                else replace(
                                    ob,
                                    parent=parent,
                                    verdict="REFUTED",
                                    action_taken="hold",
                                )
                            )
                        mid = self.append(
                            f"{cid}-{tag}-s{s_idx}-ss",
                            bad_body,
                            generation=pins_now[idx].ref.key.scope_revision,
                            previous_pin=pins_now[idx],
                            provenance=replace(pin_prov[idx], run=run),
                        )
                        interior_pins.append(mid)
                        pins_now[idx] = mid
                        cur_body = replace(ob, parent=parent)
                        reissued = self.append(
                            f"{cid}-{tag}-s{s_idx}-ss-reissue",
                            cur_body,
                            generation=pins_now[idx].ref.key.scope_revision,
                            previous_pin=pins_now[idx],
                            provenance=replace(pin_prov[idx], run=run),
                        )
                        pins_now[idx] = reissued
                        seg_nodes[idx].append((reissued, cur_body, run))

                elif step_kind == "same":
                    # Same body under unchanged parent (seals "same"), then renew + repeat.
                    for idx in active_indices:
                        if idx != target_index:
                            continue
                        cur_body = replace(orig_bodies[idx], parent=parent)
                        mid = self.append(
                            f"{cid}-{tag}-s{s_idx}-same",
                            cur_body,
                            generation=pins_now[idx].ref.key.scope_revision,
                            previous_pin=pins_now[idx],
                            provenance=replace(pin_prov[idx], run=run),
                        )
                        interior_pins.append(mid)
                        pins_now[idx] = mid
                    parent, parent_expiry, root_grant = advance_scope(
                        parent,
                        parent_expiry,
                        fresh_family=False,
                        next_run=next_run,
                        fault=step_grant_fault,
                        root_grant=root_grant,
                    )
                    for idx in active_indices:
                        cur_body = replace(orig_bodies[idx], parent=parent)
                        new_pin = self.append(
                            f"{cid}-{tag}-s{s_idx}-after-same-{idx}",
                            cur_body,
                            generation=generation,
                            previous_pin=pins_now[idx],
                            provenance=replace(pin_prov[idx], run=run),
                        )
                        pins_now[idx] = new_pin
                        seg_nodes[idx].append((new_pin, cur_body, run))

                elif step_kind in (
                    "aba",
                    "bad_rec",
                    "fail",
                    "unmeasured",
                    "unresolved",
                    "reserved",
                    "withdraw",
                    "retracted",
                    "released",
                    "release_failed",
                ):
                    mid_run = digest(f"{cid}-run-{s_idx}-mid") if change_run else None
                    if step_kind == "withdraw":
                        for idx in active_indices:
                            if idx != target_index:
                                continue
                            ob = orig_bodies[idx]
                            w_reason = (
                                "changed_input"
                                if isinstance(ob, d.PremiseCheckpoint)
                                else "intervening_change"
                            )
                            inv_pin = self.invalidate(
                                pins_now[idx],
                                w_reason,
                                provenance=replace(pin_prov[idx], run=run),
                                tag=f"{cid}-s{s_idx}-wd",
                            )
                            interior_pins.append(inv_pin)
                            pins_now[idx] = inv_pin
                        parent, parent_expiry, root_grant = advance_scope(
                            parent,
                            parent_expiry,
                            fresh_family=False,
                            next_run=next_run,
                            fault=step_grant_fault,
                            root_grant=root_grant,
                        )
                        for idx in active_indices:
                            cur_body = replace(orig_bodies[idx], parent=parent)
                            new_pin = self.append(
                                f"{cid}-{tag}-s{s_idx}-reissue-{idx}",
                                cur_body,
                                generation=generation,
                                previous_pin=pins_now[idx],
                                provenance=replace(pin_prov[idx], run=run),
                            )
                            pins_now[idx] = new_pin
                            seg_nodes[idx].append((new_pin, cur_body, run))
                    else:
                        parent, parent_expiry, root_grant = advance_scope(
                            parent,
                            parent_expiry,
                            fresh_family=False,
                            next_run=mid_run,
                            fault=step_grant_fault,
                            root_grant=root_grant,
                        )
                        for idx in active_indices:
                            if idx == target_index:
                                ob = orig_bodies[idx]
                                mid_prov = replace(pin_prov[idx], run=run)
                                if step_kind == "aba":
                                    mid_body = _changed_body(ob, parent, f"s{s_idx}")
                                elif step_kind == "bad_rec":
                                    mid_body = replace(ob, parent=parent)
                                    mid_prov = replace(
                                        mid_prov,
                                        **{
                                            recorder_field: digest(
                                                f"{cid}-badrec-{s_idx}"
                                            )
                                        },
                                    )
                                elif step_kind == "retracted":
                                    assert isinstance(ob, d.PremiseCheckpoint)
                                    mid_body = replace(
                                        ob,
                                        parent=parent,
                                        verdict="REFUTED",
                                        action_taken="withdraw",
                                    )
                                elif step_kind == "fail":
                                    if isinstance(ob, d.Observation):
                                        mid_body = replace(
                                            ob,
                                            parent=parent,
                                            outcome=d.ObservationStatus.FAILED,
                                            gaps=("failed",),
                                        )
                                    else:
                                        mid_body = replace(
                                            ob,
                                            parent=parent,
                                            verdict="REFUTED",
                                            action_taken="hold",
                                        )
                                elif step_kind == "unmeasured":
                                    assert isinstance(ob, d.Observation)
                                    mid_body = _slot_body(ob, parent, "unmeasured")
                                elif step_kind in ("unresolved", "reserved"):
                                    assert isinstance(ob, d.Observation)
                                    mid_body = _slot_body(ob, parent, step_kind)
                                elif step_kind in ("released", "release_failed"):
                                    assert isinstance(ob, d.Observation)
                                    ok = step_kind == "released"
                                    mid_body = replace(
                                        ob,
                                        parent=parent,
                                        subject="assignment",
                                        assignment=d.Assignment(
                                            "writer", "released", digest("destination")
                                        ),
                                        outcome=d.ObservationStatus.OK
                                        if ok
                                        else d.ObservationStatus.FAILED,
                                        coverage=d.Coverage(
                                            1,
                                            1,
                                            ob.coverage.inventory,
                                            ob.coverage.result,
                                        )
                                        if ok
                                        else d.Coverage(1, 0),
                                        gaps=() if ok else ("failed",),
                                    )
                                else:
                                    raise AssertionError(step_kind)
                                mid = self.append(
                                    f"{cid}-{tag}-s{s_idx}-mid-{idx}",
                                    mid_body,
                                    generation=generation,
                                    previous_pin=pins_now[idx],
                                    provenance=mid_prov,
                                )
                                interior_pins.append(mid)
                                pins_now[idx] = mid
                            else:
                                cur_body = replace(orig_bodies[idx], parent=parent)
                                np = self.append(
                                    f"{cid}-{tag}-s{s_idx}-clean1-{idx}",
                                    cur_body,
                                    generation=generation,
                                    previous_pin=pins_now[idx],
                                    provenance=replace(pin_prov[idx], run=run),
                                )
                                pins_now[idx] = np
                                seg_nodes[idx].append((np, cur_body, run))
                        parent, parent_expiry, root_grant = advance_scope(
                            parent,
                            parent_expiry,
                            fresh_family=False,
                            next_run=next_run,
                            root_grant=root_grant,
                        )
                        if omit_mid_link and is_last:
                            for idx in range(len(pins_now)):
                                if idx == target_index:
                                    continue
                                nb = replace(orig_bodies[idx], parent=parent)
                                np = self.append(
                                    f"{cid}-{tag}-final-other-{idx}",
                                    nb,
                                    generation=generation,
                                    provenance=replace(pin_prov[idx], run=run),
                                )
                                carried.append(
                                    Link(
                                        np, seg_start[idx], seg_body[idx], seg_run[idx]
                                    )
                                )
                                pins_now[idx] = np
                                seg_start[idx] = np
                                seg_nodes[idx] = [(np, nb, run)]
                        for idx in active_indices:
                            cur_body = replace(orig_bodies[idx], parent=parent)
                            np = self.append(
                                f"{cid}-{tag}-s{s_idx}-rest-{idx}",
                                cur_body,
                                generation=generation,
                                previous_pin=pins_now[idx],
                                provenance=replace(pin_prov[idx], run=run),
                            )
                            pins_now[idx] = np
                            seg_nodes[idx].append((np, cur_body, run))
                else:
                    raise AssertionError(f"unknown step_kind: {step_kind}")

            if reenter_family:
                # Append rev=2 back in first_family_pin's family (F1@1 -> F2@1 -> F1@2).
                prev_p = pins_now[target_index]
                prev_b = replace(orig_bodies[target_index], parent=parent)
                prev_r = run
                flush_segment(target_index)
                parent, parent_expiry, root_grant = advance_scope(
                    parent, parent_expiry, fresh_family=False, root_grant=root_grant
                )
                re_body = replace(orig_bodies[target_index], parent=parent)
                re_pin = self.append(
                    f"{cid}-{tag}-reenter",
                    re_body,
                    generation=generation,
                    previous_pin=first_family_pin,
                    provenance=replace(pin_prov[target_index], run=run),
                )
                carried.append(Link(re_pin, prev_p, prev_b, prev_r))
                pins_now[target_index] = re_pin
                seg_nodes[target_index] = [(re_pin, re_body, run)]
                seg_start[target_index] = re_pin

            for idx in range(len(pins_now)):
                if omit_mid_link and idx == target_index:
                    carried.append(
                        Link(pins_now[idx], seg_start[idx], seg_body[idx], seg_run[idx])
                    )
                else:
                    flush_segment(idx)

            for old_pin, old_body, kind in deferred_old:
                if kind == "withdraw_old":
                    w_reason = (
                        "changed_input"
                        if isinstance(old_body, d.PremiseCheckpoint)
                        else "intervening_change"
                    )
                    self.invalidate(
                        old_pin,
                        w_reason,
                        provenance=primary.RECORDER,
                        tag=f"{cid}-old-wd",
                    )
                elif kind == "fail_old":
                    bad = (
                        replace(
                            old_body,
                            parent=parent,
                            outcome=d.ObservationStatus.FAILED,
                            gaps=("failed",),
                        )
                        if isinstance(old_body, d.Observation)
                        else replace(
                            old_body,
                            parent=parent,
                            verdict="REFUTED",
                            action_taken="hold",
                        )
                    )
                    self.append(
                        f"{cid}-old-fail-{old_pin.position}",
                        bad,
                        generation=generation,
                        previous_pin=old_pin,
                        run_id=run,
                    )
                else:
                    self.append(
                        f"{cid}-old-touch-{old_pin.position}",
                        replace(old_body, parent=parent),
                        generation=generation,
                        previous_pin=old_pin,
                        run_id=run,
                    )
            return pins_now

        for i in range(3):
            question = digest(f"{cid}-counterexample-{i}")
            body = d.PremiseCheckpoint(
                parent,
                "approval",
                self.action,
                sentences[i],
                question,
                q_expected[i],
                digest(f"{cid}-source-{i}"),
                digest(f"{cid}-bytes-{i}"),
                q_actual[i],
                "CONFIRMED",
                "proceed",
                primary.PIN,
            )
            if which == "revised-answer" and i == 0:
                previous_body = replace(
                    body,
                    premise="A separate helper protects the write.",
                    actual=digest(f"{cid}-unprotected"),
                    verdict=d13_verdict,
                    action_taken=d13_action,
                )
                previous_run = run
                previous = self.append(
                    f"{cid}-decision-0",
                    previous_body,
                    generation=generation,
                    run_id=run,
                )
            probe_body = replace(
                primary.observation(parent, "evidence"),
                coverage=d.Coverage(1, 1, body.expected, body.actual),
            )
            probe = self.append(
                f"{cid}-evidence-{i}",
                probe_body,
                generation=generation,
                run_id=run,
            )
            if i == 0 and which == "probe":
                target_scope = parent
                target_original = probe
                if steps:
                    (probe,) = apply_steps("probe", [probe], 0)
                body = replace(body, parent=parent)
            if which == "revised-answer" and i == 0:
                assert previous is not None
                decision = self.append(
                    f"{cid}-revised",
                    body,
                    generation=generation,
                    previous_pin=previous,
                    run_id=run,
                )
            else:
                decision = self.append(
                    f"{cid}-decision-{i}",
                    body,
                    generation=generation,
                    run_id=run,
                )
            decisions.append(decision)
            observed.append(
                Evidence(
                    decision,
                    probe,
                    body.source,
                    body.source_digest,
                    body.actual,
                    digest("r42"),
                    question,
                    premise.checkpoint_digest(body),
                )
            )
            if i == 0 and which in ("answer", "revised-answer"):
                target_scope = parent
                target_original = decision
                if steps:
                    new_p, new_d = apply_steps("answer", [probe, decision], 1)
                    decisions[0] = new_d
                    live_dec = self.db.check_current(new_d).record
                    assert isinstance(live_dec, d.PremiseCheckpoint)
                    observed[0] = replace(
                        observed[0],
                        probe=new_p,
                        decision=new_d,
                        checkpoint=premise.checkpoint_digest(live_dec),
                    )

        effect = self.append(
            f"{cid}-effect",
            primary.observation(parent, "artifact"),
            generation=generation,
            run_id=run,
        )
        if which == "effect":
            target_scope = parent
            target_original = effect
            if steps:
                flat: list[d.VersionRef] = []
                for row in observed:
                    flat.extend((row.probe, row.decision))
                flat.append(effect)
                updated = apply_steps("effect", flat, len(flat) - 1)
                for idx, row in enumerate(observed):
                    np, nd = updated[2 * idx], updated[2 * idx + 1]
                    cur_b = self.db.check_current(nd).record
                    assert isinstance(cur_b, d.PremiseCheckpoint)
                    decisions[idx] = nd
                    observed[idx] = replace(
                        row,
                        probe=np,
                        decision=nd,
                        checkpoint=premise.checkpoint_digest(cur_b),
                    )
                effect = updated[-1]

        # Build malformed or shared link mutations if requested.
        if shared_mode:
            live0, live1 = observed[0].probe, observed[1].probe
            # Find live0's carry links and attach live1 to either the intermediate or root.
            by_cur = {link.current: link for link in carried}
            cur = live0
            path: list[Link] = []
            while cur in by_cur:
                path.append(by_cur[cur])
                cur = by_cur[cur].original
            assert path
            chosen = path[0] if shared_mode == "intermediate" else path[-1]
            carried.append(replace(chosen, current=live1))

        if malformed == "dangling":
            now = self.db.clock.now_ns()
            ex_sc = self.append(
                f"{cid}-dang-sc",
                replace(self.base_scope, expires=clock.utc_stamp(now + 10**8)),
                generation=1,
                run_id=run,
            )
            live_p = observed[0].probe
            lb = self.db.check_current(live_p).record
            assert isinstance(lb, d.Observation)
            ex_orig_b = replace(
                primary.observation(ex_sc, "evidence"), coverage=lb.coverage
            )
            ex_orig = self.append(
                f"{cid}-dang-orig", ex_orig_b, generation=1, run_id=run
            )
            self.clock.set(now + 10**8)
            ex_cur = self.append(
                f"{cid}-dang-cur",
                replace(ex_orig_b, parent=parent),
                generation=generation,
                run_id=run,
            )
            carried.append(Link(ex_cur, ex_orig, ex_orig_b, run))
        elif malformed == "dup-live":
            now = self.db.clock.now_ns()
            ex_sc = self.append(
                f"{cid}-dup-sc",
                replace(self.base_scope, expires=clock.utc_stamp(now + 10**8)),
                generation=1,
                run_id=run,
            )
            live_p = observed[0].probe
            lb = self.db.check_current(live_p).record
            assert isinstance(lb, d.Observation)
            ex_orig_b = replace(
                primary.observation(ex_sc, "evidence"), coverage=lb.coverage
            )
            ex_orig = self.append(
                f"{cid}-dup-orig", ex_orig_b, generation=1, run_id=run
            )
            self.clock.set(now + 10**8)
            carried.append(Link(live_p, ex_orig, ex_orig_b, run))
        elif malformed == "dup-mid":
            assert target_original is not None
            mid_link = next(
                link for link in carried if link.original == target_original
            )
            carried.append(mid_link)
        elif malformed == "self-live":
            live_p = observed[0].probe
            lb = self.db.check_current(live_p).record
            assert isinstance(lb, d.Observation)
            carried.append(Link(live_p, live_p, lb, run))
        elif malformed == "self-hist":
            assert target_original is not None
            ob = self.db.check_current(target_original).record
            assert isinstance(ob, d.Observation | d.PremiseCheckpoint)
            carried.append(Link(target_original, target_original, ob, run))

        measurements = tuple(
            self.append(
                f"{cid}-{subject}",
                primary.observation(parent, subject),
                generation=generation,
                run_id=run,
            )
            for subject in primary.SUBJECTS[2:]
        )
        sweep = self.append(
            f"{cid}-sweep",
            primary.observation(parent, "ownership"),
            generation=generation,
            run_id=run,
        )
        selected = tuple(decisions)
        claim = self.append(
            f"{cid}-claim",
            d.Claim(
                digest("proposed"),
                "status",
                "supported",
                "checked",
                ("read",),
                (d.Evidence(digest("artifact"), "outcome"),),
                (parent, *selected, effect, sweep),
                "pending",
                None,
            ),
            generation=generation,
            run_id=run,
        )
        trail = primary.History(
            self.db, parent, selected, effect, sweep, measurements, claim, ()
        )
        step_dict, owner = claims_fixture.checked_handoff(trail)
        step_dict["boundary"] = "acceptance"
        if self.op_context is not None:
            owner.context = self.op_context
        with claims_fixture.prepared(step_dict, owner) as call:
            if self.op_context is None and owner.context is not None:
                self.op_context = owner.context
            req = call.request
            assert req.intake and req.scope and req.intake.boundary == "handoff"
            tested = observed[1]
            expected_dec = self.db.check_current(tested.decision).record
            assert isinstance(expected_dec, d.PremiseCheckpoint)
            test_obs = replace(
                primary.observation(req.scope, "evidence"),
                role=req.role,
                runtime=req.intake.runtime,
                outcome=d.ObservationStatus.OK,
                gaps=(),
                coverage=d.Coverage(1, 1, expected_dec.expected, tested.actual),
            )
            reopen = primary.event(
                f"{cid}-reopened", test_obs, project=self.tenant_project
            )
            retest_pin = self.db.append(
                replace(
                    reopen,
                    ref=replace(reopen.ref, key=req.scope.ref.key),
                    provenance=replace(
                        reopen.provenance, run=req.run, source="recorder"
                    ),
                ),
                expected_revision=0,
            ).version
            all_links = tuple(reversed(carried)) if reverse_links else tuple(carried)
            exp_links = tuple(carried_explicit)
            part_links = tuple(carried_partial)
            if previous is not None and previous_body is not None:
                assert previous_run is not None
                ans_first = next(
                    se.pin
                    for se in self.events
                    if se.pin.ref.family == previous.ref.family
                    and se.pin.revision == previous.revision + 1
                )
                rev_link = Link(ans_first, previous, previous_body, previous_run)
                all_links = (*all_links, rev_link)
                exp_links = (*exp_links, rev_link)
                part_links = (*part_links, rev_link)
            exchange_step = challenges.Exchange(
                request=req,
                submission=call.submission,
                selected=selected,
                sources=tuple(observed),
                riskiest=selected[1],
                retest=Reread(tested, req.actor, req.run, retest_pin),
                links=all_links,
            )
            ref_links = tuple(
                ref.CarryLink(lnk.current, lnk.original, lnk.body, lnk.run)
                for lnk in all_links
            )
            assert target_original is not None
            return _BuiltCase(
                db=self.db,
                events=self.events[case_event_start:],
                step=exchange_step,
                call=call,
                sources_pins=tuple((s.probe, s.decision) for s in observed),
                effect=effect,
                live_scope=parent,
                ref_links=ref_links,
                now_ns=self.db.clock.now_ns(),
                target_original=target_original,
                target_scope=target_scope,
                interior_pins=interior_pins,
                explicit_links=exp_links,
                partial_links=part_links,
            )


# ==============================================================================
# Shared module-scoped pools (minimizes SQLite & fixture creation overhead)
# ==============================================================================


@pytest.fixture(scope="module")
def edit_pool(tmp_path_factory: pytest.TempPathFactory) -> _StorePool:
    with patch.object(files, "_sync", skip_fixture_sync):
        return _StorePool(tmp_path_factory.mktemp("carry-edit"), action="edit")


@pytest.fixture(scope="module")
def assign_pool(tmp_path_factory: pytest.TempPathFactory) -> _StorePool:
    with patch.object(files, "_sync", skip_fixture_sync):
        return _StorePool(tmp_path_factory.mktemp("carry-assign"), action="assign")


# ==============================================================================
# Named Recheck 1 red cases (D-19 .. D-23)
# ==============================================================================


@pytest.mark.parametrize("field", ["actor", "source_id", "source_digest"])
@patch.object(files, "_sync", skip_fixture_sync)
def test_d19_cross_family_rejects_changed_recorder_identity(
    edit_pool: _StorePool, field: Literal["actor", "source_id", "source_digest"]
) -> None:
    if field == "actor":
        control = edit_pool.build(
            which="answer", steps=("cross", "repeat"), change_run=True
        )
        assert _run_both(control) == (("allow", None, None), ("allow", None, None))

    bad = edit_pool.build(
        which="answer",
        steps=("cross_bad_rec", "repeat"),
        change_run=True,
        recorder_field=field,
    )
    actual, expected = _run_both(bad)
    assert expected == ("hold", "unanchored", "inspect_effects")
    assert actual == expected


@pytest.mark.parametrize("which", ["probe", "answer", "effect", "revised-answer"])
@patch.object(files, "_sync", skip_fixture_sync)
def test_d19_three_crossing_recorder_swap_and_restore_holds(
    edit_pool: _StorePool,
    which: Literal["probe", "answer", "effect", "revised-answer"],
) -> None:
    bad = edit_pool.build(
        which=which,
        steps=("cross", "cross_bad_rec", "cross_restore_rec"),
        change_run=True,
    )
    actual, expected = _run_both(bad)
    assert expected == ("hold", "unanchored", "inspect_effects")
    assert actual == expected


@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize("reverse_links", [False, True])
@patch.object(files, "_sync", skip_fixture_sync)
def test_d20_shared_intermediate_probe_holds_checklist_only(
    edit_pool: _StorePool, depth: int, reverse_links: bool
) -> None:
    steps = ("cross",) * depth
    control = edit_pool.build(
        which="answer",
        steps=steps,
        reverse_links=reverse_links,
        same_probe_results=True,
    )
    assert _run_both(control) == (("allow", None, None), ("allow", None, None))

    live0, live1 = control.sources_pins[0][0], control.sources_pins[1][0]
    chosen = next(link for link in control.step.links if link.current == live0)
    shared_links = (
        (replace(chosen, current=live1), *control.step.links)
        if reverse_links
        else (*control.step.links, replace(chosen, current=live1))
    )
    actual, expected = _run_both(control.with_links(shared_links))
    assert expected == ("hold", "checklist-only", "inspect_effects")
    assert actual == expected


@pytest.mark.parametrize(
    ("steps", "action", "want_reason"),
    [
        (("withdraw_old", "aba"), "edit", "revoked"),
        (("unmeasured", "cross", "aba"), "edit", "failed"),
        (("unresolved", "cross", "aba"), "assign", "failed"),
        (("reserved", "cross", "aba"), "assign", "failed"),
        (("fail", "cross", "withdraw"), "edit", "revoked"),
        (("withdraw", "cross", "fail"), "edit", "revoked"),
        (("same_scope_released",), "assign", "revoked"),
        (("same_scope_fail",), "edit", "failed"),
    ],
)
@patch.object(files, "_sync", skip_fixture_sync)
def test_d21_later_change_never_masks_earlier_withdrawal_or_failure(
    edit_pool: _StorePool,
    assign_pool: _StorePool,
    steps: tuple[str, ...],
    action: d.Action,
    want_reason: str,
) -> None:
    pool = edit_pool if action == "edit" else assign_pool
    built = pool.build(which="probe", steps=steps)
    actual, expected = _run_both(built)
    assert expected == ("hold", want_reason, "inspect_effects")
    assert actual == expected


@pytest.mark.parametrize("which", ["probe", "answer", "effect", "revised-answer"])
@patch.object(files, "_sync", skip_fixture_sync)
def test_d22_explicit_consecutive_same_family_links_match_compact_form(
    edit_pool: _StorePool,
    which: Literal["probe", "answer", "effect", "revised-answer"],
) -> None:
    # Test compact, explicit, reversed explicit, and partial coalescing on the SAME SQLite history.
    built = edit_pool.build(
        which=which,
        steps=("cross", "repeat", "repeat", "repeat"),
        explicit=False,
        change_run=True,
    )
    assert len(built.explicit_links) > len(built.partial_links) > len(built.step.links)
    for variant in (
        built,
        built.with_links(built.explicit_links),
        built.with_links(tuple(reversed(built.explicit_links))),
        built.with_links(built.partial_links),
    ):
        actual, expected = _run_both(variant)
        assert expected == ("allow", None, None)
        assert actual == expected


@patch.object(files, "_sync", skip_fixture_sync)
def test_d23_three_family_same_grant_crossing_is_refused(
    edit_pool: _StorePool,
) -> None:
    control = edit_pool.build(which="probe", steps=("cross",))
    assert _run_both(control) == (("allow", None, None), ("allow", None, None))

    bad = edit_pool.build(which="probe", steps=("cross_same_grant", "cross"))
    actual, expected = _run_both(bad)
    assert expected == ("hold", "unanchored", "inspect_effects")
    assert actual == expected


# ==============================================================================
# All 31 rows of MAP_CARRY.md §2 as named cases (Condition 6)
# ==============================================================================


_TABLE_ROWS: tuple[tuple[str, dict[str, Any], VerdictTuple], ...] = (
    ("row01_uncarried_live_record", {"steps": ()}, ("allow", None, None)),
    (
        "row02_one_step_same_family_repeat",
        {"steps": ("repeat",), "change_run": True},
        ("allow", None, None),
    ),
    (
        "row03_one_step_cross_family_repeat",
        {"steps": ("cross",), "change_run": True},
        ("allow", None, None),
    ),
    (
        "row04_multi_renewal_explicit_and_compact",
        {"steps": ("repeat", "repeat", "repeat"), "explicit": True, "change_run": True},
        ("allow", None, None),
    ),
    (
        "row05_cross_then_repeat_explicit_reversed",
        {
            "steps": ("cross", "repeat", "repeat"),
            "explicit": True,
            "reverse_links": True,
            "change_run": True,
        },
        ("allow", None, None),
    ),
    (
        "row06_repeat_cross_repeat_alternating",
        {"steps": ("repeat", "cross", "repeat"), "change_run": True},
        ("allow", None, None),
    ),
    (
        "row07_d13_correction_then_explicit_carry",
        {
            "which": "revised-answer",
            "steps": ("repeat", "cross", "repeat", "repeat"),
            "explicit": True,
            "change_run": True,
        },
        ("allow", None, None),
    ),
    (
        "row08_compact_and_explicit_same_for_changed",
        {"steps": ("cross", "aba", "repeat"), "explicit": True},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row09_shared_predecessor_intermediate",
        {"which": "answer", "steps": ("cross", "cross"), "shared_mode": "intermediate"},
        ("hold", "checklist-only", "inspect_effects"),
    ),
    (
        "row10_two_links_onto_one_current",
        {"steps": ("cross", "repeat"), "malformed": "dup-mid"},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row11_dangling_link_left_over",
        {"steps": ("repeat",), "malformed": "dangling"},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row12_self_link_live",
        {"steps": ("repeat",), "malformed": "self-live"},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row13_family_reentry",
        {"steps": ("cross",), "reenter_family": True},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row14_in_between_clean_repeat",
        {"steps": ("repeat", "repeat"), "change_run": True},
        ("allow", None, None),
    ),
    (
        "row15_in_between_same_parent_rewrite",
        {"steps": ("same",)},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row16_in_between_changed_content_and_recorder",
        {"steps": ("aba", "repeat")},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row17_in_between_withdrawal",
        {"steps": ("withdraw", "aba")},
        ("hold", "revoked", "inspect_effects"),
    ),
    (
        "row18_in_between_retracted_checkpoint",
        {"which": "answer", "steps": ("retracted",)},
        ("hold", "revoked", "inspect_effects"),
    ),
    (
        "row19_in_between_released_assignment",
        {"action": "assign", "steps": ("released",)},
        ("hold", "revoked", "inspect_effects"),
    ),
    (
        "row20_in_between_failed_record",
        {"steps": ("fail", "cross", "aba")},
        ("hold", "failed", "inspect_effects"),
    ),
    (
        "row21_in_between_unresolved_assignment",
        {"action": "assign", "steps": ("unresolved", "cross", "aba")},
        ("hold", "failed", "inspect_effects"),
    ),
    (
        "row22_old_family_touched_clean_after_crossing",
        {"steps": ("touch_old",)},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row23_old_family_failed_after_crossing",
        {"steps": ("repeat", "fail_old")},
        ("hold", "failed", "inspect_effects"),
    ),
    (
        "row24_old_family_withdrawn_after_crossing",
        {"steps": ("repeat", "withdraw_old")},
        ("hold", "revoked", "inspect_effects"),
    ),
    (
        "row25_new_family_skipped_prior_history",
        {"steps": ("cross", "aba"), "omit_mid_link": True},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row26_store_gap_on_original_scope",
        {"steps": ("cross",), "_gap": "scope"},
        ("hold", "extent", d.GAP_REMEDIES["extent"]),
    ),
    (
        "row27_real_store_view_unproved",
        {"steps": ("repeat", "repeat"), "_real_unproved": True},
        ("hold", "incomplete_history", "reconcile_history"),
    ),
    (
        "row28_synthetic_view_unproved_without_gaps",
        {"steps": ("repeat",), "_syn_unproved": "history"},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row29_grant_cleanly_renewed_and_expired",
        {"steps": ("repeat", "cross", "repeat"), "change_run": True},
        ("allow", None, None),
    ),
    (
        "row30_grant_active_or_same_grant_crossing",
        {"steps": ("cross",), "grant_mode": "active"},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row31_grant_withdrawn_or_delegated_parent_withdrawn",
        {"steps": ("cross",), "grant_mode": "delegated_withdrawn"},
        ("hold", "revoked", "inspect_effects"),
    ),
)


@pytest.mark.parametrize(
    ("row_name", "spec", "want"),
    _TABLE_ROWS,
    ids=[row[0] for row in _TABLE_ROWS],
)
@patch.object(files, "_sync", skip_fixture_sync)
def test_map_carry_table_row(
    tmp_path: Path,
    edit_pool: _StorePool,
    assign_pool: _StorePool,
    row_name: str,
    spec: dict[str, Any],
    want: VerdictTuple,
) -> None:
    cfg = dict(spec)
    action: d.Action = cfg.pop("action", "edit")
    gap_target: str = cfg.pop("_gap", "")
    real_unproved: bool = cfg.pop("_real_unproved", False)
    syn_unproved: str = cfg.pop("_syn_unproved", "")

    # Isolate the on-disk SQLite corruption test (row 27) in its own store.
    if real_unproved:
        pool = _StorePool(tmp_path, action=action)
    else:
        pool = edit_pool if action == "edit" else assign_pool
    built = pool.build(**cfg)

    gaps: dict[d.VersionRef, d.GapReason] | None = None
    unproved: set[d.VersionRef] | None = None
    patch_fn: Callable[..., tuple[d.View, ...]] | None = None

    if gap_target == "scope":
        target_pin = built.target_scope
        gaps = {target_pin: "extent"}
        read = built.db.check_many

        def with_gap(
            pins: tuple[d.VersionRef, ...], **kwargs: Any
        ) -> tuple[d.View, ...]:
            vals = list(read(pins, **kwargs))
            if target_pin in pins:
                vals[pins.index(target_pin)] = d.View("gap", gaps=("extent",))
            return tuple(vals)

        patch_fn = with_gap
    elif real_unproved:
        assert len(built.interior_pins) == 1
        mid = built.interior_pins[0]
        with database.connection(built.db.root / "history", write=True) as conn:
            conn.execute("UPDATE ev SET body=x'FF' WHERE p=?", (mid.position,))
        broken = built.db.check_current(built.target_original)
        assert broken.status == "gap" and broken.unproved == mid
        gaps = {built.target_original: "incomplete_history"}
    elif syn_unproved:
        target_pin = (
            built.target_original if syn_unproved == "history" else built.target_scope
        )
        unproved = {target_pin}
        read = built.db.check_many

        def with_unproved(
            pins: tuple[d.VersionRef, ...], **kwargs: Any
        ) -> tuple[d.View, ...]:
            vals = list(read(pins, **kwargs))
            if target_pin in pins:
                idx = pins.index(target_pin)
                vals[idx] = replace(vals[idx], unproved=target_pin)
            return tuple(vals)

        patch_fn = with_unproved

    actual, expected = _run_both(
        built, gaps=gaps, unproved=unproved, check_many_patch=patch_fn
    )
    assert expected == want, (row_name, expected, want)
    assert actual == expected, (row_name, actual, expected)


# ==============================================================================
# Exhaustive real-SQLite sequence generators (always-run core + opt-in wide)
# ==============================================================================


_CORE_ALPHABET: tuple[str, ...] = (
    "repeat",
    "cross",
    "cross_bad_rec",
    "aba",
    "fail",
    "withdraw",
)

_EXTENDED_EDIT_CASES: tuple[
    tuple[
        Literal["probe", "answer", "effect", "revised-answer"], tuple[str, ...], bool
    ],
    ...,
] = (
    ("probe", ("same",), False),
    ("probe", ("same", "cross"), False),
    ("probe", ("cross", "same"), False),
    ("probe", ("cross_same_grant", "cross"), False),
    ("probe", ("cross", "cross_same_grant", "cross"), False),
    ("probe", ("bad_rec",), False),
    ("probe", ("bad_rec", "cross"), False),
    ("probe", ("cross", "bad_rec"), False),
    ("probe", ("unmeasured",), False),
    ("probe", ("unmeasured", "cross", "aba"), False),
    ("probe", ("touch_old",), False),
    ("probe", ("fail_old",), False),
    ("probe", ("withdraw_old",), False),
    ("probe", ("repeat", "touch_old"), False),
    ("probe", ("repeat", "fail_old"), False),
    ("probe", ("repeat", "withdraw_old"), False),
    ("probe", ("withdraw_old", "aba"), False),
    ("probe", ("new_time",), False),
    ("probe", ("cross", "new_time", "cross"), False),
    ("answer", ("retracted",), False),
    ("answer", ("retracted", "cross", "aba"), False),
    ("effect", ("cross", "repeat", "repeat"), True),
    ("revised-answer", ("repeat", "cross", "repeat"), True),
    ("revised-answer", ("cross", "repeat", "aba"), True),
)

_EXTENDED_ASSIGN_CASES: tuple[tuple[str, ...], ...] = (
    ("unresolved",),
    ("reserved",),
    ("released",),
    ("release_failed",),
    ("unresolved", "cross", "aba"),
    ("reserved", "cross", "aba"),
    ("released", "cross", "aba"),
    ("release_failed", "cross", "aba"),
    ("unresolved", "cross", "withdraw"),
    ("reserved", "cross", "released"),
)


_CORE_KEY_PAIRS: tuple[tuple[str, ...], ...] = (
    ("repeat", "repeat"),
    ("repeat", "aba"),
    ("aba", "repeat"),
    ("fail", "aba"),
    ("withdraw", "aba"),
    ("cross", "repeat"),
    ("cross", "aba"),
    ("cross_bad_rec", "repeat"),
    ("fail", "cross"),
    ("withdraw", "cross"),
)


def _check_sequence_variants(
    pool: _StorePool,
    seq: tuple[str, ...],
    *,
    oracle: CarryOracle = ref.reference_carry,
) -> int:
    """Compare check_challenges and `oracle` on compact and (when distinct) explicit+reversed links."""
    built = pool.build(which="probe", steps=seq, change_run=True)
    actual, expected = _run_both(built, oracle=oracle)
    assert actual == expected, (seq, "compact", actual, expected)
    checked = 1
    if built.explicit_links != built.step.links:
        exp_case = built.with_links(tuple(reversed(built.explicit_links)))
        exp_actual, exp_expected = _run_both(exp_case, oracle=oracle)
        assert exp_actual == exp_expected == actual, (
            seq,
            "explicit",
            exp_actual,
            actual,
        )
        checked += 1
    return checked


def run_core_sweep(
    pool: _StorePool, *, oracle: CarryOracle = ref.reference_carry
) -> int:
    """Always-run core generator: all 6 N=1 symbols + 10 key N=2 transitions (compact & explicit)."""
    checked = 0
    for sym in _CORE_ALPHABET:
        checked += _check_sequence_variants(pool, (sym,), oracle=oracle)
    for seq in _CORE_KEY_PAIRS:
        checked += _check_sequence_variants(pool, seq, oracle=oracle)
    return checked


def run_sequence_sweep(
    pool: _StorePool,
    *,
    lengths: tuple[int, ...],
    oracle: CarryOracle = ref.reference_carry,
) -> int:
    """Compare check_challenges against `oracle` over every sequence in `lengths`."""
    checked = 0
    for length in lengths:
        for seq in itertools.product(_CORE_ALPHABET, repeat=length):
            checked += _check_sequence_variants(pool, seq, oracle=oracle)
    return checked


def run_extended_fault_sweep(
    edit_pool: _StorePool,
    assign_pool: _StorePool,
    *,
    oracle: CarryOracle = ref.reference_carry,
) -> int:
    """Compare check_challenges against `oracle` on all 34 extended fault histories."""
    checked = 0
    for which, seq, explicit in _EXTENDED_EDIT_CASES:
        built = edit_pool.build(
            which=which, steps=seq, explicit=explicit, change_run=True
        )
        actual, expected = _run_both(built, oracle=oracle)
        assert actual == expected, (which, seq, explicit, actual, expected)
        checked += 1
    for seq in _EXTENDED_ASSIGN_CASES:
        built = assign_pool.build(which="probe", steps=seq, change_run=True)
        actual, expected = _run_both(built, oracle=oracle)
        assert actual == expected, ("assign", seq, actual, expected)
        checked += 1
    return checked


def measure_carry_cost(
    root: Path, *, include_1000: bool
) -> list[tuple[str, int, int, int, int, int, int]]:
    """Measure real SQLite batches, SQL reads, pins, rows, and writes."""
    configs: list[tuple[str, int, int, bool]] = [
        ("1-link", 1, 0, False),
        ("2-links", 2, 0, False),
        ("20-links", 20, 0, False),
        (
            "20-links+1000-unrelated" if include_1000 else "20-links+20-unrelated",
            20,
            1000 if include_1000 else 20,
            False,
        ),
    ]
    if include_1000:
        configs.extend(
            [
                ("1000-links", 1000, 0, False),
                ("1-compact-1000-renewals", 1000, 0, True),
            ]
        )
    rows: list[tuple[str, int, int, int, int, int, int]] = []
    for label, count, unrelated, compact in configs:
        pool = _StorePool(root / label)
        steps = (
            ("repeat",) * count
            if compact
            else ("cross",) * (count - 1) + ("repeat" if count > 1 else "cross",)
        )
        built = pool.build(
            which="probe",
            steps=steps,
            explicit=False,
            unrelated_records=unrelated,
        )
        call = built.call
        step = built.step
        expected_links = 1 if compact else count
        assert len(step.links) == expected_links
        with (
            patch.object(pool.db, "check_many", wraps=pool.db.check_many) as batches,
            sql_work() as sql,
        ):
            res = challenges.check_challenges(
                call.db,
                step,
                grant_verifier=call.grants,
                rules=call.receiver.rules,
                resolver=call.resolve,
                verifier=call,
                presence=primary.presence(),
                verify=lambda observed: observed == step,
            )
        assert res.verdict == "allow", (label, res)
        pins_read = sum(len(c.args[0]) for c in batches.call_args_list)
        assert batches.call_count == 2, (label, batches.call_count)
        assert sql["index_reads"] == 2, (label, sql["index_reads"])
        assert sql["sql_writes"] == 0, (label, sql["sql_writes"])
        rows.append(
            (
                label,
                len(step.links),
                batches.call_count,
                sql["index_reads"],
                pins_read,
                sql["sql_rows"],
                sql["sql_writes"],
            )
        )
    # 20 links with 0 vs unrelated records must read identical pin & row counts.
    assert rows[2][4:6] == rows[3][4:6]
    if include_1000:
        # 1 compact link over 1,000 renewals keeps bounded pin & row counts.
        assert rows[5][4] == rows[0][4]
    return rows


@patch.object(files, "_sync", skip_fixture_sync)
def test_core_generator_n1_and_key_pairs_match_reference_oracle(
    edit_pool: _StorePool,
) -> None:
    """Always-run core generator: 6 N=1 + 10 key N=2 (21 comparisons incl. explicit/reversed)."""
    assert run_core_sweep(edit_pool) == 21


@patch.object(files, "_sync", skip_fixture_sync)
def test_carry_cost_measured_core_1_2_20_links(tmp_path: Path) -> None:
    """Always-run measured cost check at 1, 2, 20, and 20 + 20 unrelated links."""
    rows = measure_carry_cost(tmp_path, include_1000=False)
    for entry in rows:
        print("CARRY_COST_CORE", *entry)


def run_wide_sweep(
    root: Path, *, oracle: CarryOracle = ref.reference_carry
) -> tuple[int, list[tuple[str, int, int, int, int, int, int]]]:
    """Wide sweep: all 402 N=1..3 compact+explicit comparisons + 34 extended + 1..1,000 link cost."""
    with patch.object(files, "_sync", skip_fixture_sync):
        edit_p = _StorePool(root / "wide-edit", action="edit")
        assign_p = _StorePool(root / "wide-assign", action="assign")
        seq_checked = run_sequence_sweep(edit_p, lengths=(1, 2, 3), oracle=oracle)
        ext_checked = run_extended_fault_sweep(edit_p, assign_p, oracle=oracle)
        assert seq_checked == 258 + 144
        assert ext_checked == 34
        cost_rows = measure_carry_cost(root / "cost", include_1000=True)
        return seq_checked + ext_checked, cost_rows


if __name__ == "__main__":
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="carry-wide-") as td:
        total_cases, cost_rows = run_wide_sweep(Path(td))
    elapsed = time.monotonic() - started
    print(f"WIDE_SWEEP_OK cases={total_cases} stores=8 elapsed_s={elapsed:.2f}")
    for entry in cost_rows:
        print("CARRY_COST_TABLE", *entry)
