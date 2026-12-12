"""Regression inventory, separate from the readiness of individual proposals.

Register one callable per proposal via run_matrix({3: check_times}). A checker
gets all available inputs for that proposal in one tuple and yields one Outcome
per input ID. The payload contains project, scenario and ordered steps. The
time checker maps denial to hold, permission to allow and observation to report.

Each input resource inputs/<unit>-NN.json maps a case ID to its ordered list
of step objects. Only that unit's inputs belong there. Missing slices remain
pending. A declaration is never a substitute for an executed result. The
release gate supplies inventory.json bytes from its independently approved
base as expected_inventory. A candidate cannot approve its own remap.
"""

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from importlib.resources import files
from importlib.resources.abc import Traversable
from typing import Any, Literal, cast

from harness_core.errors import HarnessError

type Verdict = Literal["allow", "hold", "report"]
type State = Literal["pass", "fail", "pending"]
type Identity = tuple[str, int]
type Steps = tuple[dict[str, object], ...]
type Checker = Callable[[tuple[CaseInput, ...]], Iterable[Outcome]]


class Fault(StrEnum):
    MALFORMED = "malformed_payload"
    DUPLICATE = "duplicate"
    REORDER = "reordered_delivery"
    MIXED = "mixed_versions"
    REVOKED = "revocation_at_effect"
    DISAPPEARED = "disappeared_file"
    INTERRUPTED = "interrupted_write"
    RESUME = "resume_after_compaction"
    CANCELLED = "cancellation"
    TIMEOUT = "timeout"
    ROLLBACK = "rollback"
    RACE = "simultaneous_assignments"
    PACKAGING = "packaging"
    LEAK = "leak_scan"


@dataclass(frozen=True)
class CaseInput:
    id: str
    proposal: int
    payload: dict[str, Any]


@dataclass(frozen=True)
class Outcome:
    id: str
    verdict: Verdict
    reason: str | None = field(default=None, kw_only=True)
    effects: tuple[str, ...] = field(default=(), kw_only=True)
    counts: tuple[tuple[str, int], ...] = field(default=(), kw_only=True)
    steps: tuple[Verdict, ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        # Counters are a JSON object. Preserve duplicate keys for validation.
        # Only steps and effects carry sequence semantics.
        if type(self.counts) is tuple and len(self.counts) > 1:
            object.__setattr__(self, "counts", tuple(sorted(self.counts)))

    def validate(self) -> None:
        _check(
            type(self.id) is str
            and type(self.verdict) is str
            and self.verdict in ("allow", "hold", "report")
        )
        _check(self.reason is None or type(self.reason) is str)
        _check(
            type(self.effects) is tuple and all(type(x) is str for x in self.effects)
        )
        _check(
            type(self.counts) is tuple and len(dict(self.counts)) == len(self.counts)
        )
        _check(
            all(type(k) is str and type(v) is int and v >= 0 for k, v in self.counts)
        )
        _check(
            type(self.steps) is tuple
            and all(
                type(x) is str and x in ("allow", "hold", "report") for x in self.steps
            )
        )


@dataclass(frozen=True)
class Case:
    id: str
    proposals: tuple[int, ...]
    kind: Literal["red", "positive", "near_miss"]
    fault_kind: Fault | None
    project: Literal["acme", "example"]
    scenario: str
    expected: dict[int, Outcome]
    payload_by_proposal: dict[int, Steps]

    def fingerprint(self) -> str:
        from dataclasses import asdict

        data = asdict(self)
        del data["payload_by_proposal"]
        return hashlib.sha256(
            json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


@dataclass(frozen=True)
class MatrixReport:
    state: State
    expected: frozenset[Identity]
    executed: frozenset[Identity]
    missing: frozenset[Identity]
    duplicate: frozenset[Identity]
    unexpected: frozenset[Identity]
    failed: frozenset[Identity]
    pending: frozenset[Identity]
    cases: dict[str, State]
    issues: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return self.state == "pass"


def _check(ok: bool) -> None:
    if not ok:
        raise HarnessError("matrix_invalid")


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    _check(len(items) == len(result))
    return result


def _invalid_number(_: str) -> None:
    raise HarnessError("matrix_invalid")


def _load(raw: bytes) -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads(
        raw, object_pairs_hook=_unique, parse_constant=_invalid_number
    )
    _check(type(parsed) is dict and bool(parsed))
    return parsed


def _expected(case_id: str, spec: dict[str, Any]) -> Outcome:
    _check(set(spec) <= {"verdict", "reason", "counts", "steps", "effects"})
    item = Outcome(
        case_id,
        spec["verdict"],
        reason=spec.get("reason"),
        counts=tuple((k, v) for k, v in spec.get("counts", {}).items()),
        steps=tuple(spec.get("steps", ())),
        effects=tuple(spec.get("effects", ())),
    )
    item.validate()
    return item


def corpus(*, resource_root: Traversable | None = None) -> tuple[Case, ...]:
    """Load v1 declarations and join the available producer slices by (ID, proposal)."""
    root = files(__name__) if resource_root is None else resource_root
    declarations = _load(root.joinpath("cases.json").read_bytes())
    _check(
        set(declarations) == {"schema", "cases"}
        and declarations["schema"] == "agent-harness/matrix/1"
    )
    slices: dict[str, dict[int, Steps]] = {}
    for path in sorted(root.joinpath("inputs").iterdir(), key=lambda x: x.name):
        if not path.name.endswith(".json"):
            continue
        match = re.fullmatch(r"[a-z0-9]+-([0-9]{2})\.json", path.name)
        if not match:
            raise HarnessError("matrix_invalid")
        p = int(match[1])
        for case_id, steps in _load(path.read_bytes()).items():
            parts = slices.setdefault(case_id, {})
            _check(p not in parts and type(steps) is list and bool(steps))
            _check(all(type(v) is dict and bool(v) for v in cast(list[object], steps)))
            parts[p] = tuple(cast(list[dict[str, object]], steps))
    cases: list[Case] = []
    for row in declarations["cases"]:
        _check(
            set(row)
            == {
                "id",
                "proposals",
                "kind",
                "fault_kind",
                "project",
                "scenario",
                "expected",
            }
        )
        key = row["id"]
        match = re.fullmatch(r"([0-9]{2})\.([rgn])\.[a-z0-9-]+", key)
        if not match:
            raise HarnessError("matrix_invalid")
        proposals: tuple[int, ...] = tuple(row["proposals"])
        _check(int(match[1]) in proposals and len(set(proposals)) == len(proposals))
        _check(all(type(p) is int and 1 <= p <= 17 for p in proposals))
        _check(row["kind"] == {"r": "red", "g": "positive", "n": "near_miss"}[match[2]])
        _check(
            row["project"] in ("acme", "example")
            and type(row["scenario"]) is str
            and bool(row["scenario"].strip())
        )
        fault = Fault(row["fault_kind"]) if row["fault_kind"] is not None else None
        _check(set(row["expected"]) == {str(p) for p in proposals})
        expectations = {p: _expected(key, row["expected"][str(p)]) for p in proposals}
        inputs = slices.pop(key, {})
        _check(inputs.keys() <= set(proposals))
        _check(3 not in proposals or 3 in inputs)
        cases.append(
            Case(
                key,
                proposals,
                row["kind"],
                fault,
                row["project"],
                row["scenario"],
                expectations,
                inputs,
            )
        )
    _check(not slices and bool(cases))
    return tuple(cases)


def run_matrix(
    checkers: Mapping[int, Checker],
    *,
    expected_inventory: bytes | None = None,
    resource_root: Traversable | None = None,
) -> MatrixReport:
    """Compare every execution, including a partial or exceptional checker, against the independently pinned catalog."""
    expected: set[Identity] = set()
    executed: set[Identity] = set()
    duplicate: set[Identity] = set()
    unexpected: set[Identity] = set()
    failed: set[Identity] = set()
    pending: set[Identity] = set()
    issues: list[str] = []
    cases: dict[str, State] = {}
    batches: dict[int, list[CaseInput]] = {}
    targets: dict[Identity, Outcome] = {}
    try:
        raw = (
            (files(__name__) if resource_root is None else resource_root)
            .joinpath("inventory.json")
            .read_bytes()
            if expected_inventory is None
            else expected_inventory
        )
        inventory = _load(raw)
        _check(
            inventory["schema"] == "agent-harness/matrix-inventory/1"
            and bool(inventory["cases"])
        )
        for key, row in inventory["cases"].items():
            expected.update((key, p) for p in row["proposals"])
        _check(
            all(
                type(p) is int and 1 <= p <= 17 and callable(fn)
                for p, fn in checkers.items()
            )
        )
        discovered: set[str] = set()
        for case in (
            corpus() if resource_root is None else corpus(resource_root=resource_root)
        ):
            key = case.id
            _check(key not in discovered)
            discovered.add(key)
            entry = inventory["cases"][key]
            _check(
                entry["sha256"] == case.fingerprint()
                and tuple(entry["proposals"]) == case.proposals
            )
            for p in case.proposals:
                pair = (key, p)
                targets[pair] = case.expected[p]
                if p not in case.payload_by_proposal or p not in checkers:
                    pending.add(pair)
                    continue
                steps = case.payload_by_proposal[p]
                _check(bool(steps))
                payload = {
                    "project": case.project,
                    "scenario": case.scenario,
                    "steps": list(steps),
                }
                batches.setdefault(p, []).append(CaseInput(key, p, payload))
        _check(discovered == set(inventory["cases"]) and targets.keys() == expected)
    except Exception:
        issues.append("invalid_inventory_or_input")
    if not issues:
        for p, batch in batches.items():
            wanted = {(item.id, p) for item in batch}
            try:
                for outcome in checkers[p](tuple(batch)):
                    _check(type(outcome) is Outcome)
                    outcome.validate()
                    pair = (outcome.id, p)
                    if pair not in wanted:
                        unexpected.add(pair)
                    elif pair in executed:
                        duplicate.add(pair)
                    else:
                        executed.add(pair)
                        if outcome != targets[pair]:
                            failed.add(pair)
            except Exception:
                issues.append("checker_failed")
                failed.update(wanted)
    missing = expected - pending - executed
    failed.update(missing | duplicate)
    for pair in expected:
        name = pair[0]
        if pair in failed or issues and not executed:
            cases[name] = "fail"
        elif cases.get(name) != "fail" and pair in pending:
            cases[name] = "pending"
        else:
            cases.setdefault(name, "pass")
    state: State = (
        "fail"
        if issues or failed or unexpected
        else "pending"
        if pending or not executed
        else "pass"
    )
    return MatrixReport(
        state,
        frozenset(expected),
        frozenset(executed),
        frozenset(missing),
        frozenset(duplicate),
        frozenset(unexpected),
        frozenset(failed),
        frozenset(pending),
        cases,
        tuple(issues),
    )
