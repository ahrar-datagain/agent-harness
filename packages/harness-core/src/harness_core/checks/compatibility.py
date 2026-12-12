"""Compare a receiver's observations with the dependencies of individual steps.

The receiver obtains current, scoped observations from their publishers. A key
identifies one capability in one context. A mode or provider shared by several
observations belongs in the key or in the required fields. No ambient lookups
and no authority to act come from this comparison.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from harness_core.decisions import model
from harness_core.errors import HarnessError

type Fields = Mapping[str, str | int | bool]
type Generation = tuple[int, int]
type Status = Literal["proved", "unknown", "incompatible"]
CURRENT: Generation = (int(model.SCHEMA.rsplit("/", 1)[1]), model.MEANING)


@dataclass(frozen=True)
class Need:
    """One dependency selected by policy, including all versions present in a store."""

    key: str
    steps: tuple[str, ...]
    fields: Fields
    kind: Literal["proof", "hook", "skill", "store", "rollback", "payload"] = "proof"
    sole: bool = False
    records: tuple[Generation, ...] = ()
    holds: tuple[str, ...] = ()


@dataclass(frozen=True)
class Fact:
    """Trusted receiver input. None means unmeasured, even for an empty set."""

    key: str
    fields: Fields
    verified: bool = True
    reads: tuple[Generation, ...] | None = None
    held: tuple[str, ...] | None = None
    refused: model.Kind | None = None
    payload: str | None = None


@dataclass(frozen=True)
class Result:
    key: str
    steps: tuple[str, ...]
    status: Status
    reason: str
    remedy: str
    waits: bool


def _named(name: object) -> bool:
    return type(name) is str and bool(name.strip()) and "*" not in name


def _valid(pair: Generation) -> bool:
    return (
        type(pair) is tuple
        and len(pair) == 2
        and all(type(n) is int and n > 0 for n in pair)
    )


def _compare(need: Need, fact: Fact | None, duplicate: bool) -> Result:
    def answer(status: Status, reason: str, remedy: str) -> Result:
        waits = status != "proved"
        if need.kind == "hook" and waits and need.sole is False:
            waits = False
            remedy = "Give the hook no credit. Check the step at the receiver."
        return Result(need.key, need.steps, status, reason, remedy, waits)

    def unknown(reason: str) -> Result:
        return answer(
            "unknown", reason, "Obtain current evidence from the named producer."
        )

    if (
        not _named(need.key)
        or not need.steps
        or not all(map(_named, need.steps))
        or need.kind not in ("proof", "hook", "skill", "store", "rollback", "payload")
        or type(need.sole) is not bool
    ):
        return unknown("invalid requirement")
    if duplicate:
        return unknown("ambiguous observations")
    if fact is None or fact.verified is not True:
        return unknown("no verified observation")
    if need.kind in ("store", "rollback"):
        if fact.refused is not None:
            family = (
                fact.refused
                if fact.refused in ("scope", "premise", "observation", "claim")
                else "decision"
            )
            return answer(
                "incompatible",
                f"refused {family} record",
                "Ask the lead to reconcile the whole store. A rebuild can leave a lasting gap.",
            )
        if not need.records or not all(map(_valid, need.records)):
            return unknown("unmeasured store generations")
        if fact.reads is None or not all(map(_valid, fact.reads)):
            return unknown("unmeasured reader")
        if not set(need.records).issubset(fact.reads):
            return answer(
                "incompatible",
                "incompatible-reader",
                "Ask the lead for a reader covering every stored format and meaning.",
            )
    elif need.records:
        return unknown("store versions require a store reader")
    if need.kind == "rollback":
        if not {"policy", "reader"} <= need.fields.keys():
            return unknown("missing rollback identity")
        if fact.held is None or not all(map(_named, need.holds + fact.held)):
            return unknown("current holds unverified")
        if not set(need.holds).issubset(fact.held):
            return answer(
                "incompatible",
                "lost hold",
                "Preserve every current hold before rolling back.",
            )
    elif need.holds:
        return unknown("holds require rollback evidence")
    if need.kind == "payload":
        if fact.payload is None:
            return unknown("record missing")
        try:
            model.decode(fact.payload)
        except HarnessError:
            return answer(
                "incompatible",
                "bad-payload",
                "Ask the lead to reconcile the refused decision record.",
            )
    elif need.kind != "store" and not need.fields:
        return unknown("empty requirement")

    for name, value in need.fields.items():
        if (
            not _named(name)
            or type(value) not in (str, int, bool)
            or (type(value) is str and not _named(value))
        ):
            return unknown("invalid required field")
        try:
            observed = fact.fields[name]
        except KeyError:
            return unknown(f"missing field {name}")
        if type(observed) is not type(value):
            return unknown(f"invalid field {name}")
        if observed != value:
            if need.kind == "skill":
                return answer(
                    "unknown",
                    "skill text changed",
                    "Sessions using this skill can reread its updated references now.",
                )
            if need.kind == "hook":
                return unknown(f"hook {name} changed")
            if need.kind == "rollback":
                return answer(
                    "incompatible",
                    "stale-rollback",
                    "Restore the matching reader and policy together.",
                )
            return unknown(f"{name} changed")
    return answer("proved", "required facts match", "Keep the normal receiver checks.")


def check_compatibility(
    needs: Iterable[Need], facts: Iterable[Fact]
) -> tuple[Result, ...]:
    """Visit each observation once. An ambiguous key affects only its own uses."""
    by_key: dict[str, Fact] = {}
    duplicates: set[str] = set()
    for fact in facts:
        if not _named(fact.key):
            continue
        if fact.key in by_key:
            duplicates.add(fact.key)
        by_key[fact.key] = fact
    results: list[Result] = []
    for need in needs:
        try:
            result = _compare(need, by_key.get(need.key), need.key in duplicates)
        except (
            AttributeError,
            TypeError,
            ValueError,
            LookupError,
            RuntimeError,
            HarnessError,
        ):
            result = _compare(need, None, False)
        results.append(result)
    return tuple(results)
