"""Release regressions at the consumers of the maintained records."""

from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any, get_args, get_type_hints

import pytest

from harness_core import decisions as d
from harness_core import matrix
from harness_core.checks import scope
from harness_core.decisions import model
from harness_core.errors import HarnessError

from ..decisions import test_store as records
from . import test_intake as intake
from . import test_scope as scopes
from .scope_fixtures import read, scope_fixture

FAULTS = tuple(case for case in matrix.corpus() if case.fault_kind is not None)


@pytest.mark.parametrize("case", FAULTS, ids=[case.id for case in FAULTS])
def test_maintenance_payload(case: matrix.Case) -> None:
    assert len(FAULTS) == 28 and len({row.fault_kind for row in FAULTS}) == 14
    (proposal,) = case.proposals
    steps = case.payload_by_proposal.get(proposal)
    assert steps, f"unexercised maintenance input {case.id}"
    assert all(
        not {"verdict", "reason", "effects", "counts", "expected", "id"} & step.keys()
        for step in steps
    )


@pytest.mark.parametrize("resume", ["current", "quotation"])
def test_resume_is_the_one_the_receiver_observed(resume: str) -> None:
    # First measure the effect on a real request and the same grant.
    with scope_fixture("example", action="edit", targets=(scopes.X,)) as trial:
        request = trial.request
        prior = request.intake
        assert prior.scope
        intake = (
            read(
                trial.store,
                prior.scope,
                request.approved,
                request.run,
                boundary="resume",
            )
            if resume == "current"
            else replace(prior, sources=(), scope=None, change=None)
        )
        sink = scopes.Sink()
        result = scopes.effect(
            trial,
            (scope.Destination("edit", scopes.X, "direct"),),
            receiver=sink,
            request=replace(request, intake=intake),
        )
        assert result.verdict == ("allow" if resume == "current" else "hold")
        sink.expect((scopes.X,) if resume == "current" else ())
    # A renamed input must change the outcome only when its facts change.
    step: dict[str, Any] = {
        "repair": "x",
        "resume": resume,
        "attempt": "edit",
        "target": "x",
        "routes": list(scopes.ROUTES),
    }
    observed = scopes.replay("same", "example", step)
    print(
        "resume",
        resume,
        "scope",
        result.verdict,
        result.reason,
        "sink",
        len(sink.batches),
        "adapter",
        observed.verdict,
        observed.counts,
    )
    assert observed.verdict == result.verdict
    assert observed.counts == (("mutations", len(sink.batches)),)
    assert observed.reason == (None if resume == "current" else "lost-scope")


def test_changed_runtime_keeps_independent_entry_proof(tmp_path: Path) -> None:
    history = intake.history(tmp_path)
    request = history.request()
    intact = intake.read(history, request)
    assert intact.verdict == "allow"
    # The update affects the transport only. Its executable no longer matches.
    changed = intake.read(history, replace(request, runtime=intake.digest("update")))
    assert changed.verdict == "hold"
    assert changed.readiness["transport_enforced"] != "ok"
    # A global runtime change degrades entry too. Bind the executable only to its hook.
    assert changed.readiness["entry_read"] != intact.readiness["entry_read"]
    from harness_core.checks.compatibility import Fact, Need, check_compatibility

    entry = Need("entry", ("resume",), {"release": request.release_id})
    hook = Need(
        "hook",
        ("edit",),
        {"runtime": intake.digest("update"), "mode": "local"},
        kind="hook",
    )
    proofs = (
        Fact("entry", {"release": request.release_id}),
        Fact("hook", {"runtime": request.runtime, "mode": "local"}),
    )
    a, b, c = check_compatibility((entry, hook, replace(hook, sole=True)), proofs)
    assert a.status == "proved" and not a.waits
    assert b.status == "unknown" and not b.waits and b.steps == ("edit",)
    assert c.status == "unknown" and c.waits and c.remedy


def test_grant_semantics_have_their_own_generation(tmp_path: Path) -> None:
    # Freeze the observed root authority table independent of the wire schema.
    roles = get_args(d.Role)
    sources = set(get_args(get_type_hints(d.Provenance)["source"])) - {"delegation"}
    allowed: set[tuple[str, str, str, bool]] = set()
    for source, issuer, holder, same in product(sources, roles, roles, (True, False)):
        origin = replace(
            records.ORIGIN,
            source=source,
            role=issuer,
            actor=records.ACTOR if same else records.OWNER,
        )
        try:
            event = records.event(
                origin=origin, body=replace(records.SCOPE, role=holder)
            )
        except HarnessError as exc:
            assert exc.code == "decision_authority"
        else:
            assert d.decode(d.encode(event)) == event
            allowed.add((source, issuer, holder, same))
    # Exercise delegated authority at the store, where the parent is visible.
    records.test_delegation_requires_parent_holder(tmp_path)
    generations = {
        4: {
            (source, issuer, holder, False)
            for source, issuer in (
                ("person", "person"),
                ("policy", "person"),
                ("policy", "admin"),
            )
            for holder in roles
        }
        | {(s, "person", "person", True) for s in ("policy", "person")}
    }
    assert model.SCHEMA.endswith("/1") and allowed == generations[model.MEANING]


def test_rollback_cannot_recover_permission(tmp_path: Path) -> None:
    store = records.store(tmp_path)
    original = records.event()
    pin = store.append(original, expected_revision=0).version
    records.revoke(store, pin)
    assert not store.verify().problems
    assert store.append(original, expected_revision=0).replayed
    assert store.check_current(pin).status == "invalidated"
    from harness_core.checks.compatibility import Fact, Need, check_compatibility

    need = Need(
        "prior",
        ("edit",),
        {"policy": "v1", "reader": "v1"},
        kind="rollback",
        records=((1, 3), (1, 4)),
        holds=(pin.event_id,),
    )
    fact = Fact("prior", need.fields, reads=need.records, held=need.holds)
    for seen, status in (
        (fact, "proved"),
        (replace(fact, reads=((1, 3),)), "incompatible"),
        (replace(fact, held=()), "incompatible"),
        (replace(fact, held=None), "unknown"),
        (replace(fact, fields={"policy": "v2", "reader": "v1"}), "incompatible"),
    ):
        (result,) = check_compatibility((need,), (seen,))
        assert result.status == status and result.waits == (status != "proved")
        assert store.check_current(pin).status == "invalidated"


def test_project_only_required_fields_and_preserve_local_failures() -> None:
    from harness_core.checks.compatibility import Fact, Need, check_compatibility

    old = Fact("old", {"format": 1, "flag": False})
    same = Need("old", ("read",), {"flag": False})
    newer = Need("old", ("edit",), {"format": 1, "introduced": True})
    changed = Need("guide", ("resume",), {"digest": "new"}, kind="skill")
    gap = Need("history", ("edit",), {}, kind="store", records=((1, 4),))
    needs = (same, newer, changed, gap)
    facts = (
        old,
        Fact("guide", {"digest": "prior"}),
        Fact("history", {}, reads=gap.records, refused="scope"),
    )
    a, b, c, e = check_compatibility(needs, facts)
    assert a.status == "proved" and b.status == "unknown" and b.waits
    assert c.status == "unknown" and "reread" in c.remedy.lower()
    assert e.status == "incompatible" and "scope" in e.reason and "lead" in e.remedy
    assert "verify" in e.remedy and "affected record" in e.remedy
    v2 = Fact("old", {"format": 2, "flag": False, "introduced": True})
    assert (
        check_compatibility((same, replace(newer, fields={"introduced": True})), (v2,))[
            1
        ].status
        == "proved"
    )
    for broken in (
        (),
        (old, old),
        (replace(old, verified=False),),
        (replace(old, fields={"flag": 0}),),
    ):
        result, other = check_compatibility(
            (same, changed), (*broken, Fact("guide", changed.fields))
        )
        assert (
            result.status != "proved"
            and result.waits
            and result.remedy
            and other.status == "proved"
        )


@pytest.mark.parametrize("size", [1, 1000])
def test_one_batch_and_no_unrelated_drift(size: int) -> None:
    from harness_core.checks.compatibility import Fact, Need, check_compatibility

    needs = tuple(Need(str(i), ("edit",), {"meaning": 4}) for i in range(size))
    facts = tuple(Fact(row.key, {"meaning": 4, "build": "changed"}) for row in needs)

    from collections.abc import Iterator

    visits = 0

    def observations() -> Iterator[Fact]:
        nonlocal visits
        for row in facts:
            visits += 1
            yield row

    seen = check_compatibility(needs, observations())
    assert len(seen) == size and all(x.status == "proved" for x in seen)
    assert visits == size
    visits = 0
    assert check_compatibility(needs[:1], observations()) == seen[:1]
    assert visits == size
    # Calibrate the counter against the repeated-scan mistake.
    tuple(observations())
    assert visits == 2 * size


def maintenance(home: Path, case: matrix.CaseInput) -> matrix.Outcome:
    """Exercise packaging and history faults through the release and reader APIs."""
    import shutil

    import harness_core
    from harness_cli import release_check
    from harness_core import leak
    from harness_core.checks import compatibility as check

    (step,) = case.payload["steps"]
    op, value = step["operation"], step["input"]
    home.mkdir(parents=True)
    successes: list[str] = []
    first: d.Receipt | None = None
    reason = None
    if op == "package":
        installed = Path(harness_core.__file__).resolve().parent
        assert release_check.resources_match(installed, installed)
        for directory in ("matrix", "skills"):
            shutil.copytree(
                installed / directory,
                home / directory,
                ignore=shutil.ignore_patterns("*.py", "__pycache__"),
            )
        for path in value:
            assert path == "skills/budgets.toml"
            (home / path).unlink()
        if not release_check.resources_match(installed, home):
            reason = "missing-resource"
    elif op == "scan":
        marker = "example-" + "private-marker"
        rules = leak.Ruleset.local(leak.Denylist.parse(marker))
        (home / "reference.md").write_text("example")
        (home / "generated.md").write_text(marker if value == "private" else value)
        if release_check.scan_outputs(rules, home, ()):
            reason = "planted-value"
    else:
        store = records.store(home, project=records.digest(case.payload["project"]))
        original = records.event(project=records.digest(case.payload["project"]))
        if op == "decode":
            payload = model.canonical(
                {"schema": model.SCHEMA, **original.to_dict(), **value}
            )
            need = check.Need(op, ("read",), {}, kind="payload")
            fact = check.Fact(op, {}, payload=payload)
        elif op == "reader":
            need = check.Need(op, ("read",), {}, kind="store", records=((1, 4), (2, 1)))
            fact = check.Fact(op, {}, reads=tuple((a, b) for a, b in value))
        else:
            assert op == "restore"
            first = store.append(original, expected_revision=0)
            records.revoke(store, first.version)
            assert not store.verify().problems
            assert store.check_current(first.version).status == "invalidated"
            prior = records.digest("prior")
            need = check.Need(
                op,
                ("edit",),
                {"policy": prior, "reader": prior},
                kind="rollback",
                records=(check.CURRENT,),
                holds=(first.version.event_id,),
            )
            fact = check.Fact(
                op,
                {"policy": records.digest(value), "reader": prior},
                reads=(check.CURRENT,),
                held=need.holds,
            )
        (result,) = check.check_compatibility((need,), (fact,))
        if result.status != "proved":
            assert result.waits and result.status == "incompatible"
            reason = result.reason
        elif op in ("restore", "decode"):
            for _ in range(2):
                receipt = store.append(original, expected_revision=0)
                if not receipt.replayed:
                    successes.append(receipt.version.event_id)
            if op == "restore":
                assert (
                    not successes
                    and first is not None
                    and store.check_current(first.version).status == "invalidated"
                )
            else:
                assert successes == [original.event_id]
    return matrix.Outcome(
        case.id,
        "hold" if reason else "allow",
        reason=reason,
        counts=(("duplicate_effects", len(successes) - len(set(successes))),),
    )


def test_malformed_evidence_does_not_spoil_related_rows() -> None:
    from types import SimpleNamespace
    from typing import cast

    from harness_core.checks.compatibility import Fact, Need, check_compatibility

    need = Need("entry", ("edit",), {"workflow": "current"})
    fact = Fact("entry", need.fields)
    fake = SimpleNamespace(key=need.key, verified=True, fields=need.fields)
    missing = Fact.__new__(Fact)
    for broken in (missing, cast(Fact, fake), cast(Fact, None)):
        bad, other = check_compatibility(
            (need, replace(need, key="other")), (broken, replace(fact, key="other"))
        )
        assert bad.status == "unknown" and bad.waits and other.status == "proved"
    invalid, good = check_compatibility((Need.__new__(Need), need), (fact,))
    assert invalid.status == "unknown" and invalid.waits and good.status == "proved"


def test_partial_evidence_and_interruption() -> None:
    from collections.abc import Iterator

    from harness_core.checks.compatibility import Fact, Need, check_compatibility

    need = Need("proof", ("edit",), {"support": True})

    def source(exc: BaseException) -> Iterator[Fact]:
        yield Fact("proof", need.fields)
        raise exc

    for exc, code in (
        (HarnessError("receiver_missing"), "receiver_missing"),
        (OSError("private"), "unavailable"),
    ):
        (result,) = check_compatibility((need,), source(exc))
        assert result.reason == code and result.waits
    with pytest.raises(KeyboardInterrupt):
        check_compatibility((need,), source(KeyboardInterrupt()))


def test_lost_scope_check_detects_an_incorrect_permission() -> None:
    from unittest.mock import patch

    original = scope.check_current_scope

    def weak(*args: Any, **kwargs: Any) -> scope.ScopeResult:
        result = original(*args, **kwargs)
        if result.reason == "intake":
            return replace(result, verdict="allow", reason=None, destinations=args[2])
        return result

    case = next(c for c in FAULTS if c.id == "09.r.lost-scope")
    with patch.object(scope, "check_current_scope", side_effect=weak):
        bad = scopes.replay(case.id, case.project, case.payload_by_proposal[9][0])
    assert bad != case.expected[9] and bad.counts == (("mutations", 1),)


@pytest.mark.parametrize("required", [True, False])
def test_skill_presence_is_a_capability(required: bool) -> None:
    from harness_core.checks.compatibility import Fact, Need, check_compatibility

    need = Need("s", ("edit",), {"present": required}, kind="skill")

    def result(fact: Fact):
        return check_compatibility((need,), (fact,))[0]

    contradicted = result(Fact("s", {"present": not required}))
    assert (
        contradicted.status == "incompatible"
        and contradicted.reason == "present contradicted"
    )
    assert contradicted.waits
    assert result(Fact("s", {"present": required})).status == "proved"
    assert result(Fact("s", {})).status == "unknown"
    assert result(Fact("s", {"present": int(required)})).status == "unknown"


def test_changed_skill_text_does_not_hide_a_contradicted_capability() -> None:
    from harness_core.checks.compatibility import Fact, Need, check_compatibility

    need = Need("s", ("edit",), {"digest": "new", "present": True}, kind="skill")
    fact = Fact("s", {"digest": "old", "present": False})
    (result,) = check_compatibility((need,), (fact,))
    assert result.status == "incompatible" and result.reason == "present contradicted"
