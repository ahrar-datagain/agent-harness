"""Model-based differential tests, 45-row specification table, and cost checks for 4B carry.

================================================================================
ALWAYS-RUN CORE VS WIDE SWEEP (MAP_CARRY.md Revision 2b)
================================================================================
- Always-run core (`uv run --offline --no-sync pytest
  packages/harness-core/tests/checks/test_carry_model.py`):
  AST oracle-independence guard, named Recheck 1 & Recheck 2 cases (D-19..D-34),
  all 45 named rows of `MAP_CARRY.md §2` (reusing shared base histories across
  overlapping positive rows), direct single-classification and unique-audit
  instrumentation on shared histories, the core multi-kind generator (all 6 N = 1
  symbols + key N = 2 transitions + subset-of-links/permutation checks), and the
  core cost check (1, 2, 20, and 20 + 20 unrelated one-step links).
- Wide sweep (one solo command:
  `PYTHONPATH=packages/harness-core uv run --offline --no-sync python -m
  tests.checks.test_carry_model`):
  Runs the full exhaustive N = 1..3 one-step sequence sweep (all 6 + 36 + 216 =
  258 histories with every intermediate record linked explicitly + reversed link
  orders), the extended multi-kind & all-grant-state sweep across all four record
  kinds (`probe`, `answer`, `effect`, `revised-answer`), the every-subset-in-
  every-order sweep on histories up to 4 links (verifying the leaving-out-links
  invariant on every ordered subset), and the full measured cost benchmark at 1,
  2, 20, 20 + 1,000 unrelated, 1,000 one-step links, and 1,003 shared links.

================================================================================
WHERE THIS GENERATOR ENDS (MAP_CARRY.md Revision 2b §6C)
================================================================================
A green run of this file (always-run core + solo wide sweep) proves agreement
between `challenges.check_challenges` and the independent plain-event oracle
(`carry_reference.reference_carry`, or any caller-supplied oracle via
`run_core_sweep(..., oracle=...)` / `run_wide_sweep(..., oracle=...)`) over real
local SQLite `DecisionStore` histories for:
  - all 45 named rows of `MAP_CARRY.md §2` and all named `D-19`..`D-34` /
    `C-03`..`D-13` cases (noting `D-24`/`D-25`/`D-33` helper coverage lives in
    `test_challenges.py` as well as direct model tests),
  - exhaustive one-step sequences up to length `N = 3` across all four record
    kinds, every subset of links in every order for histories up to 4 links,
    every intermediate record class explicitly linked, and grants in every state
    at every step,
  - real measured cost and single-classification / unique-audit instrumentation
    at 1, 2, 20, 1,000, and 1,003 shared links.

It does NOT reach:
  1. Future live `Link` producers or CLI/daemon adapters (none exist yet; the
     tests prove `check_challenges` given authenticated receiver inputs).
  2. Multi-process concurrent writer races during `check_challenges` (sequential
     history construction; store CAS races live in `tests/decisions/`).
  3. Which of two different store gaps is reported: choosing among distinct
     store gap codes across a batch is decided outside this check (in the
     store's contract next to `GAP_REMEDIES` and applied in 4A's
     `checks/claims.py`). This check guarantees only that every order of the
     links and pins it controls produces the same gap reason and remedy for one
     fixed set of gaps.
  4. Topologies beyond the exhaustive `N <= 3` / `k <= 4` subset horizon or
     arbitrary multi-pin DAGs (covered selectively by targeted long chains
     `N = 20` / `N = 1,000`, 4-link permutations and subsets, and explicit 3-pin
     shared/competing graphs, not full enumeration).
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
from harness_core.checks import challenges, claims, premise
from harness_core.checks.challenges import Evidence, Link, Reread
from harness_core.decisions import contract, database, model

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
    compact_links: tuple[Link, ...] = ()
    withdrawn_grants: tuple[d.VersionRef, ...] = ()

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
    live_faults: set[str] | frozenset[str] = frozenset(),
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
    if oracle is ref.reference_carry and live_faults:
        expected = ref.reference_carry(
            built.events,
            built.sources_pins,
            built.effect,
            built.ref_links,
            built.live_scope,
            built.now_ns,
            gaps=gaps,
            unproved=frozenset(unproved) if unproved else frozenset(),
            live_faults=live_faults,
        )
    else:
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
        self._positive_cache: dict[tuple[Any, ...], _BuiltCase] = {}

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

    def build_cached(
        self,
        *,
        which: Literal["probe", "answer", "effect", "revised-answer"] = "probe",
        steps: tuple[str, ...] = ("repeat",),
        change_run: bool = False,
        explicit: bool = True,
    ) -> _BuiltCase:
        """Reuse one stored SQLite history for overlapping read-only positive rows."""
        key = (which, steps, change_run, explicit)
        if key not in self._positive_cache:
            self._positive_cache[key] = self.build(
                which=which,
                steps=steps,
                change_run=change_run,
                explicit=explicit,
                long_final_scope=True,
            )
        return self._positive_cache[key]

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
        long_final_scope: bool = False,
    ) -> _BuiltCase:
        """Build one isolated formal acceptance Exchange inside this real SQLite store."""
        self.case_counter += 1
        cid = f"c{self.case_counter}"
        case_event_start = len(self.events)
        generation = 1
        scope_idx = 0
        step_clock = self.clock.now_ns()
        run = digest(f"{cid}-run-0") if change_run else primary.RUN
        withdrawn_grants: list[d.VersionRef] = []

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
            expire_next: bool = True,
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
                withdrawn_grants.append(root_grant)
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
            if fault in (
                "withdrawn",
                "mid_grant_withdrawn",
                "explicit_expired",
                "explicit_superseded",
            ):
                w_reason = (
                    "revoked"
                    if fault in ("withdrawn", "mid_grant_withdrawn")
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
                withdrawn_grants.append(cur_scope)
                sc, exp = make_scope(previous_pin=inv, expire_after=True)
                return sc, exp, root_grant
            if fresh_family:
                if fault != "active":
                    assert cur_expiry is not None
                    step_clock = cur_expiry
                    self.clock.set(step_clock)
                sc, exp = make_scope(previous_pin=None, expire_after=expire_next)
                return sc, exp, root_grant
            sc, exp = make_scope(previous_pin=cur_scope, expire_after=expire_next)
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
            parent, parent_expiry = make_scope(
                expire_after=not (long_final_scope and not steps)
            )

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
        carried_compact: list[Link] = []
        decisions: list[d.VersionRef] = []
        observed: list[Evidence] = []
        previous: d.VersionRef | None = None
        previous_body: d.PremiseCheckpoint | None = None
        previous_run: str | None = None
        target_original: d.VersionRef | None = None
        target_scope = parent
        interior_pins: list[d.VersionRef] = []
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
            seg_start = list(pins_now)
            seg_body = list(orig_bodies)
            seg_run = [run for _ in pins_now]
            # Every non-Withdrawal revision in the current family segment for one-step links.
            seg_nodes: list[
                list[tuple[d.VersionRef, d.Observation | d.PremiseCheckpoint, str]]
            ] = [
                [(pins_now[idx], orig_bodies[idx], run)] for idx in range(len(pins_now))
            ]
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
                compact_lnk = Link(
                    nodes[-1][0], seg_start[idx], seg_body[idx], seg_run[idx]
                )
                carried_compact.append(compact_lnk)
                if len(nodes) >= 4:
                    carried_partial.append(
                        Link(nodes[1][0], nodes[0][0], nodes[0][1], nodes[0][2])
                    )
                    carried_partial.append(
                        Link(nodes[-1][0], nodes[1][0], nodes[1][1], nodes[1][2])
                    )
                else:
                    carried_partial.append(compact_lnk)
                if explicit:
                    for a, b in zip(nodes, nodes[1:]):
                        carried.append(Link(b[0], a[0], a[1], a[2]))
                elif partial_coalesce and len(nodes) >= 4:
                    carried.append(
                        Link(nodes[1][0], nodes[0][0], nodes[0][1], nodes[0][2])
                    )
                    carried.append(
                        Link(nodes[-1][0], nodes[1][0], nodes[1][1], nodes[1][2])
                    )
                else:
                    carried.append(compact_lnk)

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
                                "mid_grant_withdrawn",
                                "explicit_expired",
                                "explicit_superseded",
                            ),
                            next_run=next_run,
                            fault=step_grant_fault,
                            root_grant=root_grant,
                            expire_next=not (long_final_scope and is_last),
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
                        carried_compact.append(cross_link)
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
                        expire_next=not (long_final_scope and is_last),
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
                        seg_nodes[idx].append((mid, bad_body, run))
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
                        seg_nodes[idx].append((mid, cur_body, run))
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
                                # D-27: explicitly link every intermediate non-Withdrawal record!
                                seg_nodes[idx].append((mid, mid_body, run))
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
                                carried_explicit.append(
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
                re_lnk = Link(re_pin, prev_p, prev_b, prev_r)
                carried.append(re_lnk)
                carried_explicit.append(re_lnk)
                carried_compact.append(re_lnk)
                pins_now[target_index] = re_pin
                seg_nodes[target_index] = [(re_pin, re_body, run)]
                seg_start[target_index] = re_pin

            for idx in range(len(pins_now)):
                if omit_mid_link and idx == target_index:
                    om_lnk = Link(
                        pins_now[idx], seg_start[idx], seg_body[idx], seg_run[idx]
                    )
                    carried.append(om_lnk)
                    carried_explicit.append(om_lnk)
                    carried_compact.append(om_lnk)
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

        if shared_mode:
            live0, live1 = observed[0].probe, observed[1].probe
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
            comp_links = tuple(carried_compact)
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
                comp_links = (*comp_links, rev_link)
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
                compact_links=comp_links,
                withdrawn_grants=tuple(withdrawn_grants),
            )


def _build_separate_middle_grant(
    pool: _StorePool,
    n: int,
    state: Literal["ended", "active", "withdrawn"],
) -> _BuiltCase:
    """Build an n-renewal same-family probe where one middle copy uses a separate grant."""
    append = pool.append
    grant: d.VersionRef | None = None
    mid_pin: d.VersionRef | None = None
    target_step = 0 if n == 2 else 1

    def record(name: str, body: d.Record, **kw: Any) -> d.VersionRef:
        nonlocal grant, mid_pin
        if name.endswith(f"-probe-s{target_step}-rep-0"):
            grant = append(
                f"{name}-separate-grant",
                replace(pool.base_scope, expires=clock.utc_stamp(10**16)),
                generation=kw["generation"],
            )
            body = replace(body, parent=grant)  # type: ignore[arg-type]
            mid_pin = append(name, body, **kw)
            return mid_pin
        return append(name, body, **kw)

    start = len(pool.events)
    with patch.object(pool, "append", record):
        built = pool.build(steps=("repeat",) * n, explicit=True)
    assert mid_pin is not None and grant is not None
    if state == "withdrawn":
        pool.invalidate(
            grant, "revoked", provenance=primary.ORIGIN, tag="mid-sep-grant"
        )
    elif state == "ended":
        append(
            f"mid-sep-renew-{grant.position}",
            pool.base_scope,
            generation=grant.ref.key.scope_revision + 1,
            previous_pin=grant,
        )
    data = {se.pin: se.event for se in pool.events[start:]}

    def exact(links: tuple[Link, ...]) -> tuple[Link, ...]:
        out: list[Link] = []
        for lnk in links:
            ev = data[lnk.original]
            assert isinstance(ev.body, d.Observation | d.PremiseCheckpoint)
            out.append(replace(lnk, body=ev.body, run=ev.provenance.run))
        return tuple(out)

    exp = exact(built.explicit_links)
    comp = exact(built.compact_links)
    part = exact(built.partial_links)
    return replace(
        built.with_links(exp),
        events=pool.events[start:],
        explicit_links=exp,
        compact_links=comp,
        partial_links=part,
        withdrawn_grants=(grant,) if state == "withdrawn" else (),
    )


def _build_superseded_active_grant(pool: _StorePool) -> _BuiltCase:
    """Build a superseded historical probe whose separate prior grant is still active (D-32)."""
    append = pool.append
    sep_grant: d.VersionRef | None = None

    def record(name: str, body: d.Record, **kw: Any) -> d.VersionRef:
        nonlocal sep_grant
        if name.endswith("-evidence-0"):
            sep_grant = append(
                f"{name}-active-separate",
                replace(pool.base_scope, expires=clock.utc_stamp(10**16)),
                generation=kw["generation"],
            )
            body = replace(body, parent=sep_grant)  # type: ignore[arg-type]
        return append(name, body, **kw)

    start = len(pool.events)
    with patch.object(pool, "append", record):
        built = pool.build(steps=("repeat",), explicit=True)
    assert sep_grant is not None
    # Confirm F@1 is genuinely superseded (status == "invalidated") while sep_grant is still live.
    orig_view = pool.db.check_current(built.target_original)
    grant_view = pool.db.check_current(sep_grant)
    assert orig_view.status == "invalidated"
    assert grant_view.status == "current"
    data = {se.pin: se.event for se in pool.events[start:]}
    fixed = tuple(
        replace(
            lnk,
            body=data[lnk.original].body,  # type: ignore[arg-type]
            run=data[lnk.original].provenance.run,
        )
        for lnk in built.explicit_links
    )
    return replace(
        built.with_links(fixed),
        events=pool.events[start:],
        explicit_links=fixed,
    )


def _build_three_step_answer_dispute(
    pool: _StorePool,
    *,
    probe_after_dispute: bool,
) -> tuple[_BuiltCase, tuple[Link, ...], tuple[Link, ...]]:
    """Build F@1 (proceed) -> F@2 (REFUTED/withdraw) -> F@3 (proceed with new evidence).

    Returns (case_with_both_steps, both_steps, last_step_only).
    """
    pool.case_counter += 1
    cid = f"disp{pool.case_counter}"
    start = len(pool.events)
    gen = 1
    step_clock = pool.clock.now_ns()
    run = primary.RUN

    sc1 = pool.append(
        f"{cid}-sc1",
        replace(pool.base_scope, expires=clock.utc_stamp(step_clock + 10**9)),
        generation=gen,
        run_id=run,
    )
    q0 = digest(f"{cid}-q0")
    old_actual = digest(f"{cid}-old-actual")
    new_actual = digest(f"{cid}-new-actual")
    exp0 = digest(f"{cid}-exp0")

    first_body = d.PremiseCheckpoint(
        sc1,
        "approval",
        pool.action,
        "A separate helper protects the write.",
        q0,
        exp0,
        digest(f"{cid}-src0"),
        digest(f"{cid}-bytes0"),
        old_actual,
        "CONFIRMED",
        "proceed",
        primary.PIN,
    )
    probe0_early: d.VersionRef | None = None
    if not probe_after_dispute:
        probe0_early = pool.append(
            f"{cid}-probe0-early",
            replace(
                primary.observation(sc1, "evidence"),
                coverage=d.Coverage(1, 1, exp0, new_actual),
            ),
            generation=gen,
            run_id=run,
        )
    ans1 = pool.append(f"{cid}-ans0", first_body, generation=gen, run_id=run)

    gen += 1
    sc2 = pool.append(
        f"{cid}-sc2",
        replace(pool.base_scope, expires=clock.utc_stamp(step_clock + 2 * 10**9)),
        generation=gen,
        previous_pin=sc1,
        run_id=run,
    )
    dispute_body = replace(
        first_body,
        parent=sc2,
        verdict="REFUTED",
        action_taken="withdraw",
    )
    ans2 = pool.append(
        f"{cid}-ans0-dispute",
        dispute_body,
        generation=gen,
        previous_pin=ans1,
        run_id=run,
    )
    probe0_mid: d.VersionRef | None = None
    p_body_1: d.Observation | None = None
    p_body_2: d.Observation | None = None
    if not probe_after_dispute:
        assert probe0_early is not None
        p_rec_1 = pool.db.check_current(probe0_early).record
        assert isinstance(p_rec_1, d.Observation)
        p_body_1 = p_rec_1
        p_body_2 = replace(p_body_1, parent=sc2)
        probe0_mid = pool.append(
            f"{cid}-probe0-mid",
            p_body_2,
            generation=gen,
            previous_pin=probe0_early,
            run_id=run,
        )

    gen += 1
    sc3 = pool.append(
        f"{cid}-sc3",
        replace(pool.base_scope, expires=clock.utc_stamp(10**16)),
        generation=gen,
        previous_pin=sc2,
        run_id=run,
    )
    if probe_after_dispute:
        probe0 = pool.append(
            f"{cid}-probe0-fresh",
            replace(
                primary.observation(sc3, "evidence"),
                coverage=d.Coverage(1, 1, exp0, new_actual),
            ),
            generation=gen,
            run_id=run,
        )
        probe_links: tuple[Link, ...] = ()
    else:
        assert probe0_early is not None and probe0_mid is not None
        assert p_body_1 is not None and p_body_2 is not None
        probe0 = pool.append(
            f"{cid}-probe0-live",
            replace(p_body_1, parent=sc3),
            generation=gen,
            previous_pin=probe0_mid,
            run_id=run,
        )
        probe_links = (
            Link(probe0_mid, probe0_early, p_body_1, run),
            Link(probe0, probe0_mid, p_body_2, run),
        )

    final_body = replace(
        first_body,
        parent=sc3,
        premise="The caller holds the lock through the write.",
        actual=new_actual,
        verdict="CONFIRMED",
        action_taken="proceed",
    )
    ans3 = pool.append(
        f"{cid}-ans0-fixed",
        final_body,
        generation=gen,
        previous_pin=ans2,
        run_id=run,
    )

    decisions: list[d.VersionRef] = [ans3]
    observed: list[Evidence] = [
        Evidence(
            ans3,
            probe0,
            final_body.source,
            final_body.source_digest,
            final_body.actual,
            digest("r42"),
            q0,
            premise.checkpoint_digest(final_body),
        )
    ]
    sentences = (
        "The destination belongs to the selected scope.",
        "The reader verifies the whole artifact.",
    )
    for idx, text in enumerate(sentences, start=1):
        qi = digest(f"{cid}-q{idx}")
        bi = d.PremiseCheckpoint(
            sc3,
            "approval",
            pool.action,
            text,
            qi,
            digest(f"{cid}-exp{idx}"),
            digest(f"{cid}-src{idx}"),
            digest(f"{cid}-bytes{idx}"),
            digest(f"{cid}-act{idx}"),
            "CONFIRMED",
            "proceed",
            primary.PIN,
        )
        pi = pool.append(
            f"{cid}-probe-{idx}",
            replace(
                primary.observation(sc3, "evidence"),
                coverage=d.Coverage(1, 1, bi.expected, bi.actual),
            ),
            generation=gen,
            run_id=run,
        )
        di = pool.append(f"{cid}-dec-{idx}", bi, generation=gen, run_id=run)
        decisions.append(di)
        observed.append(
            Evidence(
                di,
                pi,
                bi.source,
                bi.source_digest,
                bi.actual,
                digest("r42"),
                qi,
                premise.checkpoint_digest(bi),
            )
        )

    effect = pool.append(
        f"{cid}-effect",
        primary.observation(sc3, "artifact"),
        generation=gen,
        run_id=run,
    )
    measurements = tuple(
        pool.append(
            f"{cid}-{subj}",
            primary.observation(sc3, subj),
            generation=gen,
            run_id=run,
        )
        for subj in primary.SUBJECTS[2:]
    )
    sweep = pool.append(
        f"{cid}-sweep",
        primary.observation(sc3, "ownership"),
        generation=gen,
        run_id=run,
    )
    selected = tuple(decisions)
    claim = pool.append(
        f"{cid}-claim",
        d.Claim(
            digest("proposed"),
            "status",
            "supported",
            "checked",
            ("read",),
            (d.Evidence(digest("artifact"), "outcome"),),
            (sc3, *selected, effect, sweep),
            "pending",
            None,
        ),
        generation=gen,
        run_id=run,
    )
    trail = primary.History(
        pool.db, sc3, selected, effect, sweep, measurements, claim, ()
    )
    step_dict, owner = claims_fixture.checked_handoff(trail)
    step_dict["boundary"] = "acceptance"
    if pool.op_context is not None:
        owner.context = pool.op_context
    with claims_fixture.prepared(step_dict, owner) as call:
        if pool.op_context is None and owner.context is not None:
            pool.op_context = owner.context
        req = call.request
        assert req.intake and req.scope and req.intake.boundary == "handoff"
        tested = observed[1]
        exp_dec = pool.db.check_current(tested.decision).record
        assert isinstance(exp_dec, d.PremiseCheckpoint)
        test_obs = replace(
            primary.observation(req.scope, "evidence"),
            role=req.role,
            runtime=req.intake.runtime,
            outcome=d.ObservationStatus.OK,
            gaps=(),
            coverage=d.Coverage(1, 1, exp_dec.expected, tested.actual),
        )
        reopen = primary.event(f"{cid}-reopen", test_obs, project=pool.tenant_project)
        retest_pin = pool.db.append(
            replace(
                reopen,
                ref=replace(reopen.ref, key=req.scope.ref.key),
                provenance=replace(reopen.provenance, run=req.run, source="recorder"),
            ),
            expected_revision=0,
        ).version
        step1 = Link(ans2, ans1, first_body, run)
        step2 = Link(ans3, ans2, dispute_body, run)
        both_steps = (*probe_links, step1, step2)
        last_step_only = (*probe_links, step2)
        ex_step = challenges.Exchange(
            request=req,
            submission=call.submission,
            selected=selected,
            sources=tuple(observed),
            riskiest=selected[1],
            retest=Reread(tested, req.actor, req.run, retest_pin),
            links=both_steps,
        )
        built = _BuiltCase(
            db=pool.db,
            events=pool.events[start:],
            step=ex_step,
            call=call,
            sources_pins=tuple((s.probe, s.decision) for s in observed),
            effect=effect,
            live_scope=sc3,
            ref_links=tuple(
                ref.CarryLink(lnk.current, lnk.original, lnk.body, lnk.run)
                for lnk in both_steps
            ),
            now_ns=pool.db.clock.now_ns(),
            target_original=ans1,
            target_scope=sc1,
            interior_pins=[ans2],
            explicit_links=both_steps,
            partial_links=last_step_only,
            compact_links=last_step_only,
        )
        return built, both_steps, last_step_only


# ==============================================================================
# Shared module-scoped pools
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
# Named Recheck 1 & Recheck 2 cases (D-19 .. D-34 + leaving-out-links)
# ==============================================================================


@pytest.mark.parametrize("field", ["actor", "source_id", "source_digest"])
@patch.object(files, "_sync", skip_fixture_sync)
def test_cross_family_rejects_changed_recorder_identity(
    edit_pool: _StorePool, field: Literal["actor", "source_id", "source_digest"]
) -> None:
    if field == "actor":
        control = edit_pool.build_cached(
            which="answer", steps=("cross", "repeat"), change_run=True
        )
        assert _run_both(control) == (("allow", None, None), ("allow", None, None))

    bad = edit_pool.build(
        which="answer",
        steps=("cross_bad_rec", "repeat"),
        explicit=True,
        change_run=True,
        recorder_field=field,
    )
    actual, expected = _run_both(bad)
    assert expected == ("hold", "unanchored", "inspect_effects")
    assert actual == expected


@pytest.mark.parametrize("which", ["probe", "answer", "effect", "revised-answer"])
@patch.object(files, "_sync", skip_fixture_sync)
def test_three_crossing_recorder_swap_and_restore_holds(
    edit_pool: _StorePool,
    which: Literal["probe", "answer", "effect", "revised-answer"],
) -> None:
    bad = edit_pool.build(
        which=which,
        steps=("cross", "cross_bad_rec", "cross_restore_rec"),
        explicit=True,
        change_run=True,
    )
    actual, expected = _run_both(bad)
    assert expected == ("hold", "unanchored", "inspect_effects")
    assert actual == expected


@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize("reverse_links", [False, True])
@patch.object(files, "_sync", skip_fixture_sync)
def test_shared_intermediate_probe_holds_checklist_only(
    edit_pool: _StorePool, depth: int, reverse_links: bool
) -> None:
    steps = ("cross",) * depth
    control = edit_pool.build(
        which="answer",
        steps=steps,
        explicit=True,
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
def test_later_change_never_masks_earlier_withdrawal_or_failure(
    edit_pool: _StorePool,
    assign_pool: _StorePool,
    steps: tuple[str, ...],
    action: d.Action,
    want_reason: str,
) -> None:
    pool = edit_pool if action == "edit" else assign_pool
    built = pool.build(which="probe", steps=steps, explicit=True)
    actual, expected = _run_both(built)
    assert expected == ("hold", want_reason, "inspect_effects")
    assert actual == expected


@pytest.mark.parametrize("which", ["probe", "answer", "effect", "revised-answer"])
@patch.object(files, "_sync", skip_fixture_sync)
def test_one_step_multi_renewal_allows_and_step_skipping_holds(
    edit_pool: _StorePool,
    which: Literal["probe", "answer", "effect", "revised-answer"],
) -> None:
    """D-26 & D-22: one-step links allow in all orders; compact/partial links hold unanchored."""
    built = edit_pool.build_cached(
        which=which,
        steps=("cross", "repeat", "repeat", "repeat"),
        change_run=True,
        explicit=True,
    )
    assert (
        len(built.explicit_links) > len(built.partial_links) > len(built.compact_links)
    )
    for variant in (
        built.with_links(built.explicit_links),
        built.with_links(tuple(reversed(built.explicit_links))),
    ):
        actual, expected = _run_both(variant)
        assert expected == ("allow", None, None)
        assert actual == expected
    for skipped in (
        built.with_links(built.compact_links),
        built.with_links(built.partial_links),
    ):
        actual, expected = _run_both(skipped)
        assert expected == ("hold", "unanchored", "inspect_effects")
        assert actual == expected


@patch.object(files, "_sync", skip_fixture_sync)
def test_three_family_same_grant_crossing_is_refused(edit_pool: _StorePool) -> None:
    control = edit_pool.build_cached(which="probe", steps=("cross",), explicit=True)
    assert _run_both(control) == (("allow", None, None), ("allow", None, None))

    bad = edit_pool.build(
        which="probe", steps=("cross_same_grant", "cross"), explicit=True
    )
    actual, expected = _run_both(bad)
    assert expected == ("hold", "unanchored", "inspect_effects")
    assert actual == expected


@pytest.mark.parametrize("n", [2, 4])
@pytest.mark.parametrize(
    ("state", "want_one_step"),
    [
        ("ended", ("allow", None, None)),
        ("active", ("hold", "unanchored", "inspect_effects")),
        ("withdrawn", ("hold", "revoked", "inspect_effects")),
    ],
)
@patch.object(files, "_sync", skip_fixture_sync)
def test_separate_middle_grant_checked_on_one_step_and_refused_when_skipped(
    edit_pool: _StorePool,
    n: int,
    state: Literal["ended", "active", "withdrawn"],
    want_one_step: VerdictTuple,
) -> None:
    """D-26: step-skipping compact link always holds unanchored; one-step enforces middle grant."""
    built = _build_separate_middle_grant(edit_pool, n, state)
    # One-step links (forward and reversed) match middle grant status.
    for variant in (
        built,
        built.with_links(tuple(reversed(built.explicit_links))),
    ):
        actual, expected = _run_both(variant)
        assert expected == want_one_step
        assert actual == expected
    # Compact and partial step-skipping links never allow; they hold unanchored.
    for skipped in (
        built.with_links(built.compact_links),
        built.with_links(built.partial_links),
    ):
        if skipped.step.links == built.explicit_links:
            continue
        actual, expected = _run_both(skipped)
        assert expected == ("hold", "unanchored", "inspect_effects")
        assert actual == expected


@pytest.mark.parametrize("which", ["answer", "revised-answer"])
@pytest.mark.parametrize(
    ("step_kind", "want_reason"),
    [("retracted", "revoked"), ("fail", "failed")],
)
@patch.object(files, "_sync", skip_fixture_sync)
def test_non_proceed_answer_linked_inside_carry_preserves_adverse_reason(
    edit_pool: _StorePool,
    which: Literal["answer", "revised-answer"],
    step_kind: Literal["retracted", "fail"],
    want_reason: str,
) -> None:
    """D-27: explicitly linking a withdrawn or held answer inside a carry preserves revoked/failed."""
    built = edit_pool.build(
        which=which, steps=(step_kind,), explicit=True, change_run=True
    )
    assert len(built.interior_pins) == 1
    mid = built.interior_pins[0]
    assert any(lnk.original == mid for lnk in built.step.links)
    for variant in (
        built,
        built.with_links(tuple(reversed(built.step.links))),
    ):
        actual, expected = _run_both(variant)
        assert expected == ("hold", want_reason, "inspect_effects")
        assert actual == expected


@pytest.mark.parametrize(
    ("change", "want_reason"),
    [
        ("withdraw_old", "revoked"),
        ("fail_old", "failed"),
        ("cross", "unanchored"),
    ],
)
@patch.object(files, "_sync", skip_fixture_sync)
def test_competing_links_onto_one_destination_return_same_reason_in_all_24_orders(
    edit_pool: _StorePool,
    change: Literal["withdraw_old", "fail_old", "cross"],
    want_reason: str,
) -> None:
    """D-28: two links onto one destination refuse identically across all 24 permutations."""
    built = edit_pool.build(steps=("cross", change, "cross"), explicit=True)
    first, _, third = built.step.links
    shortcut = replace(first, current=third.current)
    four_links = (*built.step.links, shortcut)
    want = ("hold", want_reason, "inspect_effects")
    for perm in itertools.permutations(four_links):
        actual, expected = _run_both(built.with_links(perm))
        assert expected == want, (change, perm, expected)
        assert actual == want, (change, perm, actual)


@pytest.mark.parametrize(
    ("change", "want_reason"),
    [
        ("withdraw_old", "revoked"),
        ("fail_old", "failed"),
        ("cross", "unanchored"),
    ],
)
@patch.object(files, "_sync", skip_fixture_sync)
def test_live_self_link_reads_store_and_preserves_gap_withdrawal_or_failure(
    tmp_path: Path,
    edit_pool: _StorePool,
    change: Literal["withdraw_old", "fail_old", "cross"],
    want_reason: str,
) -> None:
    """D-29a: live self-link always runs 2 store batches and never hides gap, revoked, or failed."""
    built = edit_pool.build(steps=("cross", change, "cross"), explicit=True)
    live = built.step.links[-1].current
    live_view = built.db.check_current(live)
    assert isinstance(live_view.record, d.Observation | d.PremiseCheckpoint)
    assert live_view.provenance is not None
    self_link = Link(live, live, live_view.record, live_view.provenance.run)
    with_self = built.with_links((*built.step.links, self_link))

    read = built.db.check_many
    with patch.object(built.db, "check_many", wraps=read) as batches:
        actual, expected = _run_both(with_self)
    assert batches.call_count == 2
    assert expected == ("hold", want_reason, "inspect_effects")
    assert actual == expected

    # With a genuine store gap on the first original, the store gap wins even with a self-link.
    gap_pin = built.step.links[0].original

    def marked(pins: tuple[d.VersionRef, ...], **kw: Any) -> tuple[d.View, ...]:
        return tuple(
            d.View("gap", gaps=("extent",)) if p == gap_pin else v
            for p, v in zip(pins, read(pins, **kw))
        )

    gap_actual, gap_expected = _run_both(
        with_self, gaps={gap_pin: "extent"}, check_many_patch=marked
    )
    assert gap_expected == ("hold", "extent", d.GAP_REMEDIES["extent"])
    assert gap_actual == gap_expected

    # Real on-disk unreadable interior + earlier withdrawal + live self-link (one store).
    if change == "withdraw_old":
        corrupt_pool = _StorePool(tmp_path / "d29-real-gap")
        real_case = corrupt_pool.build(
            steps=("withdraw_old", "repeat", "repeat"), explicit=False
        )
        mid = real_case.interior_pins[0]
        target = real_case.step.links[-1].original
        with database.connection(corrupt_pool.db.root / "history", write=True) as conn:
            conn.execute("UPDATE ev SET body=x'FF' WHERE p=?", (mid.position,))
        broken = corrupt_pool.db.check_current(target)
        assert broken.unproved == mid and broken.gaps == ("incomplete_history",)
        x = real_case.step.links[-1].current
        x_view = corrupt_pool.db.check_current(x)
        assert isinstance(x_view.record, d.Observation | d.PremiseCheckpoint)
        assert x_view.provenance is not None
        x_self = Link(x, x, x_view.record, x_view.provenance.run)
        r_actual, r_expected = _run_both(
            real_case.with_links((*real_case.step.links, x_self)),
            gaps={target: "incomplete_history"},
        )
        assert r_expected == ("hold", "incomplete_history", "reconcile_history")
        assert r_actual == r_expected


@pytest.mark.parametrize(
    ("change", "want_reason"),
    [
        ("withdraw_old", "revoked"),
        ("fail_old", "failed"),
        ("cross", "unanchored"),
    ],
)
@patch.object(files, "_sync", skip_fixture_sync)
def test_mismatched_live_evidence_digest_preserves_earlier_withdrawal_or_failure(
    edit_pool: _StorePool,
    change: Literal["withdraw_old", "fail_old", "cross"],
    want_reason: str,
) -> None:
    """D-29b: wrong result digest on another live source never hides revoked or failed."""
    built = edit_pool.build(steps=("cross", change, "cross"), explicit=True)
    bad_source = replace(built.step.sources[2], actual=digest("unrelated-result"))
    bad_step = replace(built.step, sources=(*built.step.sources[:2], bad_source))
    actual, expected = _run_both(
        replace(built, step=bad_step), live_faults={"unanchored"}
    )
    assert expected == ("hold", want_reason, "inspect_effects")
    assert actual == expected


@patch.object(files, "_sync", skip_fixture_sync)
def test_distinct_store_gaps_return_same_reason_across_link_orders(
    edit_pool: _StorePool,
) -> None:
    """D-30: canonical audit sorting gives the same gap reason and remedy in every link order."""
    built = edit_pool.build(steps=("cross", "cross", "cross", "cross"), explicit=True)
    pin_a = built.step.links[0].original
    pin_z = built.step.links[2].original
    gap_values: dict[d.VersionRef, d.GapReason] = {pin_a: "extent", pin_z: "busy"}
    read = built.db.check_many

    def snapshot(pins: tuple[d.VersionRef, ...], **kw: Any) -> tuple[d.View, ...]:
        return tuple(
            d.View("gap", gaps=(gap_values[p],)) if p in gap_values else v
            for p, v in zip(pins, read(pins, **kw))
        )

    fwd_actual, fwd_expected = _run_both(
        built, gaps=gap_values, check_many_patch=snapshot
    )
    rev_actual, rev_expected = _run_both(
        built.with_links(tuple(reversed(built.step.links))),
        gaps=gap_values,
        check_many_patch=snapshot,
    )
    assert fwd_actual[0] == "hold" and fwd_actual[1] in ("extent", "busy")
    assert fwd_actual == rev_actual == fwd_expected == rev_expected


@patch.object(files, "_sync", skip_fixture_sync)
def test_middle_grant_withdrawal_writes_scope_invalidation_and_holds_revoked(
    edit_pool: _StorePool,
) -> None:
    """D-31: grant_mode='mid_grant_withdrawn' writes a real scope withdrawal on step 2."""
    built = edit_pool.build(
        steps=("cross", "cross", "repeat", "cross"),
        explicit=True,
        grant_mode="mid_grant_withdrawn",
    )
    scope_withdrawals = [
        se.pin
        for se in built.events
        if se.event.operation == "invalidate" and se.pin.ref.kind == "scope"
    ]
    assert len(scope_withdrawals) == 1
    assert len(built.withdrawn_grants) == 1
    assert built.withdrawn_grants[0] == built.step.links[1].body.parent
    for variant in (
        built,
        built.with_links(tuple(reversed(built.step.links))),
    ):
        actual, expected = _run_both(variant)
        assert expected == ("hold", "revoked", "inspect_effects")
        assert actual == expected


@patch.object(files, "_sync", skip_fixture_sync)
def test_superseded_record_with_still_active_separate_grant_holds_unanchored(
    edit_pool: _StorePool,
) -> None:
    """D-32a: superseded record (status=='invalidated') with active separate grant holds."""
    built = _build_superseded_active_grant(edit_pool)
    actual, expected = _run_both(built)
    assert expected == ("hold", "unanchored", "inspect_effects")
    assert actual == expected


@patch.object(files, "_sync", skip_fixture_sync)
def test_shared_history_classifies_once_per_link_and_deduplicates_audit(
    edit_pool: _StorePool,
) -> None:
    """D-32b: assert 1 _repeat & 1 _carried per distinct link and unique sorted audit pins."""
    built = edit_pool.build(
        which="probe", steps=("cross",) * 5, explicit=True, same_probe_results=True
    )
    live1 = built.sources_pins[1][0]
    base = built.step.links
    shared_links = (*base, replace(base[-1], current=live1))
    assert len(shared_links) == 6

    for rev_order in (False, True):
        case = built.with_links(
            tuple(reversed(shared_links)) if rev_order else shared_links
        )
        seen_history: list[tuple[d.VersionRef, ...]] = []
        orig_check_claims = claims.check_claims

        def capture_claims(*args: Any, **kwargs: Any) -> Any:
            seen_history.append(kwargs["history"])
            return orig_check_claims(*args, **kwargs)

        with (
            patch.object(
                challenges, "_repeat", wraps=getattr(challenges, "_repeat")
            ) as repeat_calls,
            patch.object(
                challenges, "_carried", wraps=getattr(challenges, "_carried")
            ) as carried_calls,
            patch.object(claims, "check_claims", side_effect=capture_claims),
        ):
            actual, expected = _run_both(case)
        assert actual == expected == ("hold", "checklist-only", "inspect_effects")
        assert carried_calls.call_count == len(shared_links)
        assert repeat_calls.call_count == len(shared_links)
        assert len(seen_history) == 1
        audit_arg = seen_history[0]
        assert len(audit_arg) == len(set(audit_arg))


@patch.object(files, "_sync", skip_fixture_sync)
def test_confirmed_assignment_classifier_vs_live_subject_admissibility(
    assign_pool: _StorePool,
) -> None:
    """D-34: contract.classify returns 'repeat' on confirmed assignment; live subject rejects it."""
    built = assign_pool.build(steps=("repeat",), explicit=True)
    link = built.step.links[0]
    by_pin = {se.pin: se.event for se in built.events}
    prior = by_pin[link.original]
    assert isinstance(prior.body, d.Observation)
    cur_ev = by_pin[link.current]
    assert isinstance(cur_ev.body, d.Observation)
    confirmed_a = replace(
        prior.body,
        subject="assignment",
        assignment=d.Assignment("writer", "confirmed", digest("writer")),
    )
    prior_confirmed = replace(prior, body=confirmed_a)
    confirmed_b = replace(confirmed_a, parent=cur_ev.body.parent)
    assert contract.classify(confirmed_b, prior.provenance, prior_confirmed) == "repeat"
    # A confirmed assignment observation cannot be a live probe ("evidence") or effect ("artifact").
    live_probe_body = by_pin[built.sources_pins[0][0]].body
    live_effect_body = by_pin[built.effect].body
    assert isinstance(live_probe_body, d.Observation)
    assert live_probe_body.subject == "evidence" and live_probe_body.assignment is None
    assert isinstance(live_effect_body, d.Observation)
    assert (
        live_effect_body.subject == "artifact" and live_effect_body.assignment is None
    )
    # Submitting a real confirmed assignment observation as a live probe holds unanchored.
    assert built.call.request.intake is not None
    assign_live_body = replace(
        live_probe_body,
        subject="assignment",
        assignment=d.Assignment("writer", "confirmed", digest("writer")),
    )
    assign_pin = assign_pool.append(
        f"d34-live-assign-{assign_pool.case_counter}",
        assign_live_body,
        generation=built.live_scope.ref.key.scope_revision,
        run_id=built.call.request.intake.run,
    )
    swapped_src0 = replace(built.step.sources[0], probe=assign_pin)
    swapped_step = replace(
        built.step,
        sources=(swapped_src0, *built.step.sources[1:]),
        links=(),
    )
    res = challenges.check_challenges(
        built.call.db,
        swapped_step,
        grant_verifier=built.call.grants,
        rules=built.call.receiver.rules,
        resolver=built.call.resolve,
        verifier=built.call,
        presence=primary.presence(),
        verify=lambda observed: observed == swapped_step,
    )
    assert (res.verdict, res.reason, res.remedy) == (
        "hold",
        "unanchored",
        "inspect_effects",
    )


def _build_isolated_bad_prefix(
    pool: _StorePool,
    which: Literal["effect", "probe"],
) -> _BuiltCase:
    """Build E@1 (separate withdrawn grant) -> E@2 (clean) -> E@3 (live) with other records clean."""
    append = pool.append
    bad_grant: d.VersionRef | None = None
    suffix = "-effect" if which == "effect" else "-evidence-0"

    def record(name: str, body: d.Record, **kw: Any) -> d.VersionRef:
        nonlocal bad_grant
        if name.endswith(suffix):
            bad_grant = append(
                f"{name}-bad-prefix-grant",
                replace(pool.base_scope, expires=clock.utc_stamp(10**16)),
                generation=kw["generation"],
            )
            body = replace(body, parent=bad_grant)  # type: ignore[arg-type]
        return append(name, body, **kw)

    start = len(pool.events)
    with patch.object(pool, "append", record):
        built = pool.build(which=which, steps=("repeat", "repeat"), explicit=True)
    assert bad_grant is not None
    pool.invalidate(bad_grant, "revoked", provenance=primary.ORIGIN, tag="bad-prefix")
    data = {se.pin: se.event for se in pool.events[start:]}
    fixed = tuple(
        replace(
            lnk,
            body=data[lnk.original].body,  # type: ignore[arg-type]
            run=data[lnk.original].provenance.run,
        )
        for lnk in built.explicit_links
    )
    return replace(
        built.with_links(fixed),
        events=pool.events[start:],
        explicit_links=fixed,
        withdrawn_grants=(bad_grant,),
    )


@pytest.mark.parametrize("which", ["effect", "probe"])
@patch.object(files, "_sync", skip_fixture_sync)
def test_omitting_same_family_prefix_on_effect_or_probe_holds_unanchored(
    edit_pool: _StorePool,
    which: Literal["effect", "probe"],
) -> None:
    """Leaving-out-links invariant: omitting E@1->E@2 from a bad same-family chain never allows."""
    built = _build_isolated_bad_prefix(edit_pool, which)
    assert _run_both(built) == (
        ("hold", "revoked", "inspect_effects"),
        ("hold", "revoked", "inspect_effects"),
    )
    without_prefix = tuple(
        lnk for lnk in built.step.links if lnk.original != built.target_original
    )
    assert len(without_prefix) == len(built.step.links) - 1
    target_family = built.target_original.ref.family
    other_links = tuple(
        lnk for lnk in built.step.links if lnk.original.ref.family != target_family
    )
    target_links = tuple(
        lnk for lnk in built.step.links if lnk.original.ref.family == target_family
    )
    assert len(target_links) == 2
    for size in range(len(target_links) + 1):
        for combo in itertools.combinations(target_links, size):
            for perm in itertools.permutations(combo):
                actual, expected = _run_both(built.with_links((*other_links, *perm)))
                assert expected[0] == "hold"
                assert actual == expected
    actual_empty, expected_empty = _run_both(built.with_links(()))
    assert expected_empty[0] == "hold"
    assert actual_empty == expected_empty


@patch.object(files, "_sync", skip_fixture_sync)
def test_three_step_answer_dispute_leaving_out_links_rows_42_43_44(
    edit_pool: _StorePool,
) -> None:
    """Rows 42, 43, 44: F@1(proceed) -> F@2(REFUTED/withdraw) -> F@3(proceed with new evidence)."""
    # (i) Probe after dispute, only F@2->F@3 given -> allow.
    after_case, after_both, after_last = _build_three_step_answer_dispute(
        edit_pool, probe_after_dispute=True
    )
    assert _run_both(after_case.with_links(after_last)) == (
        ("allow", None, None),
        ("allow", None, None),
    )
    # (iii) Both steps given (in either order, probe after dispute) -> revoked.
    for order in (after_both, tuple(reversed(after_both))):
        assert _run_both(after_case.with_links(order)) == (
            ("hold", "revoked", "inspect_effects"),
            ("hold", "revoked", "inspect_effects"),
        )

    # (ii) Probe before dispute, only F@2->F@3 given -> hold unanchored.
    before_case, before_both, before_last = _build_three_step_answer_dispute(
        edit_pool, probe_after_dispute=False
    )
    assert _run_both(before_case.with_links(before_last)) == (
        ("hold", "unanchored", "inspect_effects"),
        ("hold", "unanchored", "inspect_effects"),
    )
    # (iii) Both steps given (in either order, probe before dispute) -> revoked.
    for order in (before_both, tuple(reversed(before_both))):
        assert _run_both(before_case.with_links(order)) == (
            ("hold", "revoked", "inspect_effects"),
            ("hold", "revoked", "inspect_effects"),
        )


# ==============================================================================
# All 45 rows of MAP_CARRY.md Revision 2b §2 as named cases
# ==============================================================================


_TABLE_ROWS: tuple[tuple[str, dict[str, Any], VerdictTuple], ...] = (
    (
        "row01_uncarried_live_record",
        {"steps": (), "_cache": True},
        ("allow", None, None),
    ),
    (
        "row02_one_step_same_family_repeat",
        {"steps": ("repeat",), "change_run": True, "_cache": True},
        ("allow", None, None),
    ),
    (
        "row03_one_step_cross_family_repeat",
        {"steps": ("cross",), "change_run": True, "_cache": True},
        ("allow", None, None),
    ),
    (
        "row04_multi_renewal_one_step",
        {"steps": ("repeat", "repeat", "repeat"), "change_run": True, "_cache": True},
        ("allow", None, None),
    ),
    (
        "row05_cross_then_repeat_one_step_reversed",
        {
            "steps": ("cross", "repeat", "repeat"),
            "reverse_links": True,
            "change_run": True,
            "_cache": True,
        },
        ("allow", None, None),
    ),
    (
        "row06_repeat_cross_repeat_alternating",
        {"steps": ("repeat", "cross", "repeat"), "change_run": True, "_cache": True},
        ("allow", None, None),
    ),
    (
        "row07_d13_correction_then_one_step_carry",
        {
            "which": "revised-answer",
            "steps": ("repeat", "cross", "repeat", "repeat"),
            "change_run": True,
            "_cache": True,
        },
        ("allow", None, None),
    ),
    (
        "row08_one_step_order_invariant_on_changed_history",
        {"steps": ("cross", "aba", "repeat"), "reverse_links": True},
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
        {"steps": ("repeat", "repeat"), "change_run": True, "_cache": True},
        ("allow", None, None),
    ),
    (
        "row15_in_between_same_parent_rewrite",
        {"steps": ("same",)},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row16_in_between_changed_content",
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
        {"steps": ("repeat", "cross", "repeat"), "change_run": True, "_cache": True},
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
    (
        "row32_step_skipping_compact_link_refused",
        {"steps": ("repeat", "repeat"), "_use_compact": True},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row33_step_skipping_link_over_family_withdrawal_preserves_revoked",
        {"which": "answer", "steps": ("retracted",), "_use_compact": True},
        ("hold", "revoked", "inspect_effects"),
    ),
    (
        "row34_separate_middle_grant_withdrawn_one_step",
        {"_sep_mid": "withdrawn"},
        ("hold", "revoked", "inspect_effects"),
    ),
    (
        "row35_non_proceed_checkpoint_explicitly_linked_inside_carry",
        {"which": "revised-answer", "steps": ("retracted",), "reverse_links": True},
        ("hold", "revoked", "inspect_effects"),
    ),
    (
        "row36_competing_links_onto_one_destination_with_withdrawal",
        {"steps": ("cross", "withdraw_old", "cross"), "_compete": True},
        ("hold", "revoked", "inspect_effects"),
    ),
    (
        "row37_store_gap_combined_with_live_self_link",
        {"steps": ("cross", "withdraw_old", "cross"), "_gap_self": True},
        ("hold", "extent", d.GAP_REMEDIES["extent"]),
    ),
    (
        "row38_withdrawal_combined_with_mismatched_live_digest",
        {"steps": ("cross", "withdraw_old", "cross"), "_bad_live_digest": True},
        ("hold", "revoked", "inspect_effects"),
    ),
    (
        "row39_distinct_store_gaps_same_across_link_orders",
        {"steps": ("cross", "cross", "cross", "cross"), "_distinct_gaps": True},
        ("hold", "extent", d.GAP_REMEDIES["extent"]),
    ),
    (
        "row40_superseded_record_with_still_active_separate_grant",
        {"_superseded_active": True},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row41_confirmed_assignment_classifier_and_live_subject_guard",
        {"action": "assign", "steps": ("repeat",), "_check_d34": True},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row42_three_step_answer_dispute_last_step_probe_after",
        {"_three_step_dispute": "after-last"},
        ("allow", None, None),
    ),
    (
        "row43_three_step_answer_dispute_last_step_probe_before",
        {"_three_step_dispute": "before-last"},
        ("hold", "unanchored", "inspect_effects"),
    ),
    (
        "row44_three_step_answer_dispute_both_steps_revoked",
        {"_three_step_dispute": "after-both"},
        ("hold", "revoked", "inspect_effects"),
    ),
    (
        "row45_effect_same_family_prefix_omitted_holds_unanchored",
        {"_isolated_bad_effect_prefix": True},
        ("hold", "unanchored", "inspect_effects"),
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
    use_cache: bool = cfg.pop("_cache", False)
    gap_target: str = cfg.pop("_gap", "")
    real_unproved: bool = cfg.pop("_real_unproved", False)
    syn_unproved: str = cfg.pop("_syn_unproved", "")
    use_compact: bool = cfg.pop("_use_compact", False)
    sep_mid: str = cfg.pop("_sep_mid", "")
    compete: bool = cfg.pop("_compete", False)
    gap_self: bool = cfg.pop("_gap_self", False)
    bad_live_digest: bool = cfg.pop("_bad_live_digest", False)
    distinct_gaps: bool = cfg.pop("_distinct_gaps", False)
    superseded_active: bool = cfg.pop("_superseded_active", False)
    check_d34: bool = cfg.pop("_check_d34", False)
    three_step_dispute: str = cfg.pop("_three_step_dispute", "")
    isolated_bad_effect: bool = cfg.pop("_isolated_bad_effect_prefix", False)

    if real_unproved:
        pool = _StorePool(tmp_path, action=action)
    else:
        pool = edit_pool if action == "edit" else assign_pool

    if sep_mid:
        built = _build_separate_middle_grant(
            pool,
            2,
            sep_mid,  # type: ignore[arg-type]
        )
    elif superseded_active:
        built = _build_superseded_active_grant(pool)
    elif isolated_bad_effect:
        full_bad = _build_isolated_bad_prefix(pool, "effect")
        built = full_bad.with_links(
            tuple(
                lnk
                for lnk in full_bad.step.links
                if lnk.original != full_bad.target_original
            )
        )
    elif three_step_dispute:
        probe_after = three_step_dispute.startswith("after")
        base_case, both_steps, last_only = _build_three_step_answer_dispute(
            pool, probe_after_dispute=probe_after
        )
        built = base_case.with_links(
            both_steps if three_step_dispute.endswith("both") else last_only
        )
    elif use_cache:
        rev = bool(cfg.pop("reverse_links", False))
        built = pool.build_cached(
            which=cfg.get("which", "probe"),
            steps=cfg.get("steps", ()),
            change_run=bool(cfg.get("change_run", False)),
            explicit=True,
        )
        if rev:
            built = built.with_links(tuple(reversed(built.step.links)))
    else:
        cfg.setdefault("explicit", not use_compact)
        built = pool.build(**cfg)

    if use_compact:
        built = built.with_links(built.compact_links)
    if compete:
        first, _, third = built.step.links
        built = built.with_links(
            (*built.step.links, replace(first, current=third.current))
        )

    gaps: dict[d.VersionRef, d.GapReason] | None = None
    unproved: set[d.VersionRef] | None = None
    patch_fn: Callable[..., tuple[d.View, ...]] | None = None
    live_faults: set[str] = set()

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
    elif gap_self:
        live = built.step.links[-1].current
        lv = built.db.check_current(live)
        assert isinstance(lv.record, d.Observation | d.PremiseCheckpoint)
        assert lv.provenance is not None
        built = built.with_links(
            (*built.step.links, Link(live, live, lv.record, lv.provenance.run))
        )
        gap_pin = built.step.links[0].original
        gaps = {gap_pin: "extent"}
        read = built.db.check_many

        def with_gap_self(
            pins: tuple[d.VersionRef, ...], **kwargs: Any
        ) -> tuple[d.View, ...]:
            return tuple(
                d.View("gap", gaps=("extent",)) if p == gap_pin else v
                for p, v in zip(pins, read(pins, **kwargs))
            )

        patch_fn = with_gap_self
    elif bad_live_digest:
        bad_src = replace(built.step.sources[2], actual=digest("unrelated-result"))
        built = replace(
            built, step=replace(built.step, sources=(*built.step.sources[:2], bad_src))
        )
        live_faults.add("unanchored")
    elif distinct_gaps:
        pin_a, pin_z = built.step.links[0].original, built.step.links[2].original
        gap_values: dict[d.VersionRef, d.GapReason] = {pin_a: "extent", pin_z: "busy"}
        gaps = gap_values
        read = built.db.check_many

        def with_distinct(
            pins: tuple[d.VersionRef, ...], **kwargs: Any
        ) -> tuple[d.View, ...]:
            return tuple(
                d.View("gap", gaps=(gap_values[p],)) if p in gap_values else v
                for p, v in zip(pins, read(pins, **kwargs))
            )

        patch_fn = with_distinct
        fwd_actual, fwd_expected = _run_both(
            built, gaps=gaps, check_many_patch=patch_fn
        )
        rev_actual, rev_expected = _run_both(
            built.with_links(tuple(reversed(built.step.links))),
            gaps=gaps,
            check_many_patch=patch_fn,
        )
        assert fwd_actual == rev_actual == fwd_expected == rev_expected
        assert fwd_actual[0] == "hold" and fwd_actual[1] in ("extent", "busy")
        return
    elif check_d34:
        link = built.step.links[0]
        by_pin = {se.pin: se.event for se in built.events}
        prior = by_pin[link.original]
        assert isinstance(prior.body, d.Observation)
        cur_ev = by_pin[link.current]
        assert isinstance(cur_ev.body, d.Observation)
        conf_a = replace(
            prior.body,
            subject="assignment",
            assignment=d.Assignment("writer", "confirmed", digest("writer")),
        )
        assert (
            contract.classify(
                replace(conf_a, parent=cur_ev.body.parent),
                prior.provenance,
                replace(prior, body=conf_a),
            )
            == "repeat"
        )
        assert built.call.request.intake is not None
        live_probe_body = by_pin[built.sources_pins[0][0]].body
        assert isinstance(live_probe_body, d.Observation)
        assign_pin = pool.append(
            f"row41-live-assign-{pool.case_counter}",
            replace(
                live_probe_body,
                subject="assignment",
                assignment=d.Assignment("writer", "confirmed", digest("writer")),
            ),
            generation=built.live_scope.ref.key.scope_revision,
            run_id=built.call.request.intake.run,
        )
        swapped_src0 = replace(built.step.sources[0], probe=assign_pin)
        built = replace(
            built.with_links(()),
            step=replace(
                built.step,
                sources=(swapped_src0, *built.step.sources[1:]),
                links=(),
            ),
            sources_pins=((assign_pin, swapped_src0.decision), *built.sources_pins[1:]),
            events=tuple(pool.events),
        )
        live_faults.add("unanchored")

    actual, expected = _run_both(
        built,
        gaps=gaps,
        unproved=unproved,
        check_many_patch=patch_fn,
        live_faults=live_faults,
    )
    assert expected == want, (row_name, expected, want)
    assert actual == expected, (row_name, actual, expected)


# ==============================================================================
# Exhaustive one-step, multi-kind, grant-state, and every-subset generators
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
    tuple[Literal["probe", "answer", "effect", "revised-answer"], tuple[str, ...]],
    ...,
] = (
    ("probe", ("same",)),
    ("probe", ("same", "cross")),
    ("probe", ("cross", "same")),
    ("probe", ("cross_same_grant", "cross")),
    ("probe", ("cross", "cross_same_grant", "cross")),
    ("probe", ("bad_rec",)),
    ("probe", ("bad_rec", "cross")),
    ("probe", ("cross", "bad_rec")),
    ("probe", ("unmeasured",)),
    ("probe", ("unmeasured", "cross", "aba")),
    ("probe", ("touch_old",)),
    ("probe", ("fail_old",)),
    ("probe", ("withdraw_old",)),
    ("probe", ("repeat", "touch_old")),
    ("probe", ("repeat", "fail_old")),
    ("probe", ("repeat", "withdraw_old")),
    ("probe", ("withdraw_old", "aba")),
    ("probe", ("new_time",)),
    ("probe", ("cross", "new_time", "cross")),
    ("answer", ("retracted",)),
    ("answer", ("retracted", "cross", "aba")),
    ("answer", ("fail",)),
    ("answer", ("cross", "repeat", "repeat")),
    ("effect", ("cross", "repeat", "repeat")),
    ("effect", ("aba", "repeat")),
    ("revised-answer", ("repeat", "cross", "repeat")),
    ("revised-answer", ("cross", "repeat", "aba")),
    ("revised-answer", ("retracted",)),
    ("revised-answer", ("fail",)),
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

_CORE_KEY_PAIRS: tuple[
    tuple[Literal["probe", "answer", "effect", "revised-answer"], tuple[str, ...]],
    ...,
] = (
    ("probe", ("repeat", "repeat")),
    ("probe", ("repeat", "aba")),
    ("probe", ("aba", "repeat")),
    ("probe", ("fail", "aba")),
    ("probe", ("withdraw", "aba")),
    ("probe", ("cross", "repeat")),
    ("probe", ("cross", "aba")),
    ("probe", ("cross_bad_rec", "repeat")),
    ("answer", ("retracted",)),
    ("answer", ("fail",)),
    ("effect", ("repeat", "repeat")),
    ("revised-answer", ("retracted",)),
)


def _check_one_step_sequence(
    pool: _StorePool,
    seq: tuple[str, ...],
    *,
    which: Literal["probe", "answer", "effect", "revised-answer"] = "probe",
    oracle: CarryOracle = ref.reference_carry,
) -> int:
    """Compare check_challenges and `oracle` on one-step links (forward and reversed)."""
    built = pool.build(which=which, steps=seq, explicit=True, change_run=True)
    actual, expected = _run_both(built, oracle=oracle)
    assert actual == expected, (which, seq, "forward", actual, expected)
    checked = 1
    rev = tuple(reversed(built.step.links))
    if rev != built.step.links:
        rev_actual, rev_expected = _run_both(built.with_links(rev), oracle=oracle)
        assert rev_actual == rev_expected == actual, (
            which,
            seq,
            "reversed",
            rev_actual,
            actual,
        )
        checked += 1
    return checked


def _check_all_subsets_and_orders(
    built: _BuiltCase,
    *,
    label: str,
    allow_later_original: bool = False,
    oracle: CarryOracle = ref.reference_carry,
) -> int:
    """Test every subset of `built.step.links` in every order (for <= 4 links).

    Also checks the leaving-out-links invariant: if the complete link list holds,
    no subset turns it into allow unless `allow_later_original` is explicitly true
    (a valid later D-13 correction with probe after dispute, or fresh rev-1 cross-family
    effect/record).
    """
    full_links = built.step.links
    assert len(full_links) <= 4, (label, len(full_links))
    full_actual, full_expected = _run_both(built, oracle=oracle)
    assert full_actual == full_expected, (label, "full", full_actual, full_expected)
    checked = 0
    for size in range(len(full_links) + 1):
        for combo in itertools.combinations(full_links, size):
            for perm in itertools.permutations(combo):
                actual, expected = _run_both(built.with_links(perm), oracle=oracle)
                assert actual == expected, (label, size, perm, actual, expected)
                if full_actual[0] == "hold" and actual[0] == "allow":
                    by_cur = {lnk.current: lnk for lnk in perm}
                    live_pins = (
                        *(p for pair in built.sources_pins for p in pair),
                        built.effect,
                    )
                    resolved_roots: dict[d.VersionRef, d.VersionRef] = {}
                    for lp in live_pins:
                        cur = lp
                        while cur in by_cur:
                            lnk = by_cur[cur]
                            if (
                                isinstance(lnk.body, d.PremiseCheckpoint)
                                and lnk.body.action_taken != "proceed"
                            ):
                                break
                            cur = lnk.original
                        resolved_roots[lp] = cur
                    fresh_cross_original = any(
                        root != built.target_original
                        and root.revision == 1
                        and root.ref.family != built.target_original.ref.family
                        for root in resolved_roots.values()
                    )
                    assert allow_later_original or fresh_cross_original, (
                        f"Subset turned hold into allow for {label}: "
                        f"subset={perm} roots={resolved_roots}"
                    )
                checked += 1
    return checked


def run_core_sweep(
    pool: _StorePool, *, oracle: CarryOracle = ref.reference_carry
) -> int:
    """Always-run core generator: 6 N=1 + 12 key multi-kind transitions + key subset checks."""
    checked = 0
    for sym in _CORE_ALPHABET:
        checked += _check_one_step_sequence(pool, (sym,), oracle=oracle)
    for which, seq in _CORE_KEY_PAIRS:
        checked += _check_one_step_sequence(pool, seq, which=which, oracle=oracle)
    # Core subset-of-links in every order (<= 3 links for fast default run):
    sep_wd = _build_separate_middle_grant(pool, 2, "withdrawn")
    checked += _check_all_subsets_and_orders(
        sep_wd, label="core-sep-mid-withdrawn", oracle=oracle
    )
    disp_before, _, _ = _build_three_step_answer_dispute(
        pool, probe_after_dispute=False
    )
    # Keep <= 4 links: disp_before has 4 links (2 probe carries + 2 answer links).
    checked += _check_all_subsets_and_orders(
        disp_before, label="core-dispute-probe-before", oracle=oracle
    )
    disp_after, _, _ = _build_three_step_answer_dispute(pool, probe_after_dispute=True)
    checked += _check_all_subsets_and_orders(
        disp_after,
        label="core-dispute-probe-after",
        allow_later_original=True,
        oracle=oracle,
    )
    return checked


def run_sequence_sweep(
    pool: _StorePool,
    *,
    lengths: tuple[int, ...],
    oracle: CarryOracle = ref.reference_carry,
) -> int:
    """Compare check_challenges against `oracle` over every one-step sequence in `lengths`."""
    checked = 0
    for length in lengths:
        for seq in itertools.product(_CORE_ALPHABET, repeat=length):
            checked += _check_one_step_sequence(pool, seq, oracle=oracle)
    return checked


def run_extended_fault_sweep(
    edit_pool: _StorePool,
    assign_pool: _StorePool,
    *,
    oracle: CarryOracle = ref.reference_carry,
) -> int:
    """Compare check_challenges against `oracle` on extended multi-kind & grant-state cases."""
    checked = 0
    for which, seq in _EXTENDED_EDIT_CASES:
        checked += _check_one_step_sequence(edit_pool, seq, which=which, oracle=oracle)
    for seq in _EXTENDED_ASSIGN_CASES:
        checked += _check_one_step_sequence(assign_pool, seq, oracle=oracle)
    for mode in (
        "normal",
        "active",
        "withdrawn",
        "explicit_expired",
        "explicit_superseded",
        "delegated_withdrawn",
        "mid_grant_withdrawn",
    ):
        built = edit_pool.build(
            which="probe",
            steps=("cross", "cross", "repeat"),
            explicit=True,
            grant_mode=mode,  # type: ignore[arg-type]
        )
        actual, expected = _run_both(built, oracle=oracle)
        assert actual == expected, ("grant_mode", mode, actual, expected)
        checked += 1
    for state in ("ended", "active", "withdrawn"):
        sep = _build_separate_middle_grant(
            edit_pool,
            2,
            state,  # type: ignore[arg-type]
        )
        actual, expected = _run_both(sep, oracle=oracle)
        assert actual == expected, ("sep_mid", state, actual, expected)
        checked += 1
    return checked


def run_subset_and_permutation_sweep(
    pool: _StorePool, *, oracle: CarryOracle = ref.reference_carry
) -> int:
    """Wide sweep: every subset of links in every order for histories up to 4 links."""
    checked = 0

    def _competing_withdraw() -> _BuiltCase:
        comp_base = pool.build(steps=("cross", "withdraw_old", "cross"), explicit=True)
        first, _, third = comp_base.step.links
        return comp_base.with_links(
            (*comp_base.step.links, replace(first, current=third.current))
        )

    builders: list[tuple[str, Callable[[], _BuiltCase], bool]] = [
        ("sub-clean-1", lambda: pool.build(steps=("repeat",), explicit=True), False),
        (
            "sub-clean-2",
            lambda: pool.build(steps=("cross", "repeat"), explicit=True),
            False,
        ),
        (
            "sub-clean-3",
            lambda: pool.build(steps=("repeat", "cross", "repeat"), explicit=True),
            False,
        ),
        (
            "sub-clean-4",
            lambda: pool.build(
                steps=("cross", "repeat", "cross", "repeat"), explicit=True
            ),
            False,
        ),
        (
            "sub-withdraw-old-3",
            lambda: pool.build(steps=("cross", "withdraw_old", "cross"), explicit=True),
            False,
        ),
        (
            "sub-fail-old-3",
            lambda: pool.build(steps=("cross", "fail_old", "cross"), explicit=True),
            False,
        ),
        (
            "sub-sep-mid-active-2",
            lambda: _build_separate_middle_grant(pool, 2, "active"),
            False,
        ),
        (
            "sub-sep-mid-withdrawn-2",
            lambda: _build_separate_middle_grant(pool, 2, "withdrawn"),
            False,
        ),
        (
            "sub-isolated-probe-bad-prefix-2",
            lambda: _build_isolated_bad_prefix(pool, "probe"),
            False,
        ),
        (
            "sub-same-family-aba-3",
            lambda: pool.build(steps=("repeat", "aba"), explicit=True),
            False,
        ),
        (
            "sub-answer-retracted-4",
            lambda: pool.build(which="answer", steps=("retracted",), explicit=True),
            False,
        ),
        (
            "sub-answer-fail-4",
            lambda: pool.build(which="answer", steps=("fail",), explicit=True),
            False,
        ),
        (
            "sub-revised-cross-3",
            lambda: pool.build(which="revised-answer", steps=("cross",), explicit=True),
            False,
        ),
        (
            "sub-mid-grant-wd-4",
            lambda: pool.build(
                steps=("cross", "cross", "repeat", "cross"),
                explicit=True,
                grant_mode="mid_grant_withdrawn",
            ),
            False,
        ),
        ("sub-competing-withdraw-4", _competing_withdraw, False),
        (
            "sub-dispute-after-2",
            lambda: _build_three_step_answer_dispute(pool, probe_after_dispute=True)[0],
            True,
        ),
        (
            "sub-dispute-before-4",
            lambda: _build_three_step_answer_dispute(pool, probe_after_dispute=False)[
                0
            ],
            False,
        ),
    ]

    for label, make_case, allow_later in builders:
        checked += _check_all_subsets_and_orders(
            make_case(),
            label=label,
            allow_later_original=allow_later,
            oracle=oracle,
        )
    return checked


def measure_carry_cost(
    root: Path, *, include_1000: bool
) -> list[tuple[str, int, int, int, int, int, int]]:
    """Measure real SQLite batches, SQL reads, pins, rows, and writes on one-step links."""
    configs: list[tuple[str, int, int]] = [
        ("1-link", 1, 0),
        ("2-links", 2, 0),
        ("20-links", 20, 0),
        (
            "20-links+1000-unrelated" if include_1000 else "20-links+20-unrelated",
            20,
            1000 if include_1000 else 20,
        ),
    ]
    if include_1000:
        configs.append(("1000-links", 1000, 0))
    rows: list[tuple[str, int, int, int, int, int, int]] = []
    for label, count, unrelated in configs:
        pool = _StorePool(root / label)
        steps = ("cross",) * (count - 1) + ("repeat" if count > 1 else "cross",)
        built = pool.build(
            which="probe",
            steps=steps,
            explicit=True,
            unrelated_records=unrelated,
        )
        call = built.call
        step = built.step
        assert len(step.links) == count
        with (
            patch.object(pool.db, "check_many", wraps=pool.db.check_many) as batches,
            patch.object(
                challenges, "_repeat", wraps=getattr(challenges, "_repeat")
            ) as repeat_calls,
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
        assert repeat_calls.call_count == count, (label, repeat_calls.call_count)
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
    assert rows[2][4:6] == rows[3][4:6]
    return rows


@patch.object(files, "_sync", skip_fixture_sync)
def test_core_generator_and_subset_checks_match_reference_oracle(
    edit_pool: _StorePool,
) -> None:
    """Always-run core generator: 6 N=1 + 12 multi-kind + key subset/permutation checks."""
    assert run_core_sweep(edit_pool) >= 100


@patch.object(files, "_sync", skip_fixture_sync)
def test_carry_cost_measured_core_1_2_20_links(tmp_path: Path) -> None:
    """Always-run measured cost check at 1, 2, 20, and 20 + 20 unrelated one-step links."""
    rows = measure_carry_cost(tmp_path, include_1000=False)
    for entry in rows:
        print("CARRY_COST_CORE", *entry)


def run_wide_sweep(
    root: Path, *, oracle: CarryOracle = ref.reference_carry
) -> tuple[int, list[tuple[str, int, int, int, int, int, int]]]:
    """Wide sweep: N=1..3 one-step + extended + every-subset-every-order (<=4 links) + 1..1,000 cost."""
    with patch.object(files, "_sync", skip_fixture_sync):
        edit_p = _StorePool(root / "wide-edit", action="edit")
        assign_p = _StorePool(root / "wide-assign", action="assign")
        sub_p = _StorePool(root / "wide-subsets", action="edit")
        seq_checked = run_sequence_sweep(edit_p, lengths=(1, 2, 3), oracle=oracle)
        ext_checked = run_extended_fault_sweep(edit_p, assign_p, oracle=oracle)
        sub_checked = run_subset_and_permutation_sweep(sub_p, oracle=oracle)
        cost_rows = measure_carry_cost(root / "cost", include_1000=True)
        return seq_checked + ext_checked + sub_checked, cost_rows


if __name__ == "__main__":
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="carry-wide-") as td:
        total_cases, cost_rows = run_wide_sweep(Path(td))
    elapsed = time.monotonic() - started
    print(f"WIDE_SWEEP_OK cases={total_cases} stores=8 elapsed_s={elapsed:.2f}")
    for entry in cost_rows:
        print("CARRY_COST_TABLE", *entry)
