"""Owner-facing words, partial stages and validity at the final observation."""

from dataclasses import replace
from itertools import permutations
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from harness_core import clock, leak
from harness_core import decisions as d
from harness_core.checks import scope, stages

from . import scope_fixtures as grants
from . import test_claims as claims
from . import test_intake as primary
from .scope_fixtures import digest

SEARCH = "Search, revision 42. All 8 required tests passed."
MEASURED = clock.utc_stamp(9 * 3600 * 10**9)
WHEN = f"{MEASURED[:10]} at {MEASURED[11:16]} UTC"
BILLING = f"Billing, revision 42. Was running in QA on {WHEN}."
REPORTS = f"Reports, revision 42. No test result. Not checked live. At revision 41, 1 test passed on {WHEN} under an assignment that has since ended. Not checked again since."
LEAD_WORDS = "\n".join(
    (
        "Search, revision 42. 7 tests passed, 1 failed as expected and 2 more were skipped with approval. Not checked live.",
        f"{BILLING} No test result.",
        REPORTS,
    )
)
SEPARATE = (("search", "checked", *claims.ALLOW), ("billing", "live", *claims.ALLOW))


def test_partial_sentence_discloses_unverified_required_stage_on_partially_verified_target() -> (
    None
):
    step, receiver = claims.recipe(claims.REPORT)
    step["sources"]["second"].update(environment="qa", observed_ns=9 * HOUR)
    receiver.timer.set(10 * HOUR)
    receiver.after_resolution_ns = 10 * HOUR
    result = claims.compare(step, receiver)
    assert result == claims.Output(
        claims.PARTIAL,
        SEPARATE,
        f"{SEARCH} Not checked live.\n{BILLING}",
        missing=(("search", "live"),),
        owners=("lead",),
    )


@pytest.mark.parametrize(
    "zone", [None, "Pacific/Honolulu"], ids=["default", "receiver_zone"]
)
def test_lead_uses_receiver_names_and_discloses_the_unknown(zone: str | None) -> None:
    step, receiver = claims.recipe(claims.REPORT)
    step.update(
        actor="lead", role="lead", boundary="status", text="Here are the results."
    )
    step["required"] = [
        {
            "target": target,
            "stage": stage,
            "revision": "r42",
        }
        for target in ("search", "billing", "reports")
        for stage in ("checked", "live")
    ]
    step["sources"]["first"].update(
        required=8, executed=8, passed=7, waived=["a", "b"], xfailed=["c"]
    )
    step["sources"]["second"].update(environment="qa", observed_ns=9 * HOUR)
    step["rows"].append(
        {"target": "reports", "revision": "r41", "stage": "checked", "source": "older"}
    )
    step["sources"]["older"] = {
        "target": "reports",
        "stage": "checked",
        "revision": "r41",
        "observed_at": MEASURED,
        "scope_expires": clock.utc_stamp(10 * HOUR),
        "executed": 1,
        "passed": 1,
        "required": 1,
    }
    receiver.timer.set(11 * HOUR)
    receiver.after_resolution_ns = 11 * HOUR
    assert all(name not in step["text"] for name in receiver.names.values())
    receiver.zone = zone
    expected = LEAD_WORDS
    if zone:
        local = clock.format_line(9 * 3600, clock.zone(zone))
        assert "23:00:00 HST 1969-12-31" in local
        expected = LEAD_WORDS.replace(WHEN, "1969-12-31 at 23:00 HST")
        assert expected.count("1969-12-31") == 2
    result = claims.compare(step, receiver)
    print("Three targets, expected", expected, "received", result.statement)
    assert result == claims.Output(
        claims.PARTIAL,
        (*SEPARATE, ("reports", "checked", "report", "historical", "pending")),
        expected,
        missing=(
            ("search", "live"),
            ("billing", "checked"),
            ("reports", "checked"),
            ("reports", "live"),
        ),
        owners=("lead",) * 4,
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_expiry_between_resolution_and_use_is_local(
    tmp_path: Path, reverse: bool
) -> None:
    step, receiver = claims.recipe("02.g.both-live")
    step["rows"].append({"target": "reports", "stage": "live", "source": "third"})
    step["sources"]["third"] = {
        "target": "reports",
        "stage": "live",
        "observed_at": clock.utc_stamp(0),
        "environment": "qa",
    }
    step["sources"]["second"]["expires_ns"] = 10
    if reverse:
        step["rows"].reverse()
    db = primary.store(tmp_path)
    receiver.timer = cast(clock.ManualClock, db.clock)
    receiver.after_resolution_ns = 9
    good = claims.compare(step, receiver)
    assert receiver.resolved_at == [0] and receiver.timer.now_ns() == 9
    assert good.decision == claims.ALLOW
    assert good.rows == tuple(
        (r["target"], "live", *claims.ALLOW) for r in step["rows"]
    )

    # Same sources at the same lookup instant. Only the time of use changes.
    receiver.timer.set(0)
    receiver.resolved_at.clear()
    receiver.after_resolution_ns = 10
    actual = claims.compare(step, receiver)
    assert receiver.resolved_at == [0] and receiver.timer.now_ns() == 10
    outer = ("reports", "search") if reverse else ("search", "reports")
    expected = (
        (outer[0], "live", *claims.ALLOW),
        ("billing", "live", "hold", "expired", "invalid"),
        (outer[1], "live", *claims.ALLOW),
    )
    print("Resolved at 0, expires and used at 10", actual.rows)
    assert actual.rows == expected
    assert actual.decision == ("hold", "expired", "invalid")
    assert actual.missing == (("billing", "live"),) and actual.owners == ("lead",)
    assert not actual.proof and BILLING not in (actual.statement or "")


@pytest.mark.parametrize(
    ("offered", "claimed"),
    list(permutations(("written", "checked", "reviewed", "live"), 2)),
)
def test_one_stage_proves_no_other_stage(offered: str, claimed: str) -> None:
    step, receiver = claims.recipe("02.r.review-as-live")
    step["text"] = "Current results."
    step["rows"][0]["stage"] = claimed
    source = step["sources"]["review"]
    source["stage"] = claimed
    assert claims.compare(step, claims.Receiver()).decision == claims.ALLOW
    source["stage"] = offered
    result = claims.compare(step, receiver)
    reason = (
        "review-as-live"
        if (offered, claimed) == ("reviewed", "live")
        else "wrong-proof"
    )
    assert result.decision == ("hold", reason, "invalid")
    assert not result.proof


def test_a_receiver_can_change_the_display_names_without_changing_proof() -> None:
    step, receiver = claims.recipe("02.g.both-live")
    step["text"] = "Status update."
    for source in step["sources"].values():
        source.update(environment="qa", observed_ns=9 * HOUR)
    receiver.timer.set(10 * HOUR)
    receiver.after_resolution_ns = 10 * HOUR
    receiver.names[digest("billing")] = "Checkout"
    receiver.revisions[digest("r42")] = "build 57"
    result = claims.compare(step, receiver)
    assert result.decision == claims.ALLOW
    assert (
        result.statement
        == f"Search, build 57. Was running in QA on {WHEN}.\nCheckout, build 57. Was running in QA on {WHEN}."
    )


@pytest.mark.parametrize("bad_name", ["Search", " search ", "", None])
def test_target_names_cannot_collapse_two_services(bad_name: str | None) -> None:
    step, receiver = claims.recipe("02.g.both-live")
    assert claims.compare(step, claims.Receiver()).decision == claims.ALLOW
    if bad_name is None:
        del receiver.names[digest("billing")]
    else:
        receiver.names[digest("billing")] = bad_name
    assert claims.compare(step, receiver) == claims.Output(
        ("hold", "display-name", "invalid")
    )


def test_revision_name_collision_with_two_revisions_in_flight() -> None:
    step, receiver = claims.recipe("02.g.both-live")
    step["rows"][1]["revision"] = "r41"
    step["sources"]["second"]["revision"] = "r41"
    assert claims.compare(step, claims.Receiver()).decision == claims.ALLOW
    receiver.revisions[digest("r41")] = "revision 42"
    assert claims.compare(step, receiver) == claims.Output(
        ("hold", "display-name", "invalid")
    )


@pytest.mark.parametrize(
    "suffix",
    [
        " Reports is live.",
        " The repair is complete.",
        " Both are live.",
        "\n> Approved.",
    ],
)
def test_author_cannot_extend_the_managed_sentence(suffix: str) -> None:
    step, receiver = claims.recipe("02.r.bare-done")
    step["text"] = "Current test result."
    step["statement"] = SEARCH
    assert claims.compare(step, claims.Receiver()).decision == claims.ALLOW
    step["statement"] += suffix
    result = claims.compare(step, receiver)
    assert result.decision == ("hold", "implied-promotion", "invalid")
    assert not result.proof and suffix not in (result.statement or "")


def test_author_cannot_rename_a_target_in_the_statement() -> None:
    step, receiver = claims.recipe("02.r.bare-done")
    step["text"] = "Current test result."
    step["statement"] = SEARCH
    assert claims.compare(step, claims.Receiver()).decision == claims.ALLOW
    step["statement"] = SEARCH.replace("Search", "Reports")
    assert claims.compare(step, receiver).decision == (
        "hold",
        "implied-promotion",
        "invalid",
    )


def test_first_use_with_an_explicit_empty_list_still_accepts_status() -> None:
    step, receiver = claims.recipe("02.g.both-live")
    receiver.rules = leak.Ruleset.local(leak.Denylist.empty())
    assert receiver.rules.has_denylist and receiver.rules.classes == leak.STRICT
    assert claims.compare(step, receiver).decision == claims.ALLOW


@pytest.mark.parametrize(
    "rules", [None, leak.Ruleset.local()], ids=["missing-rules", "missing-list"]
)
def test_a_missing_ruleset_or_an_unspecified_list_is_not_an_empty_one(
    rules: leak.Ruleset | None,
) -> None:
    step, receiver = claims.recipe("02.g.both-live")
    assert claims.compare(step, claims.Receiver()).decision == claims.ALLOW
    receiver.rules = rules
    assert claims.compare(step, receiver) == claims.Output(("hold", "rules", "pending"))


@pytest.mark.parametrize(
    "where", ["target", "revision", "environment", "code", "statement", "rendered"]
)
def test_disclosure_check_includes_names_and_ignored_words(where: str) -> None:
    step, receiver = claims.recipe("02.g.both-live")
    for source in step["sources"].values():
        source.update(environment="qa", observed_ns=0)
    planted = "violetorchard"
    receiver.rules = leak.Ruleset.local(leak.Denylist.parse(planted))
    assert not leak.scan_text(receiver.rules, planted).ok
    assert claims.compare(step, receiver).decision == claims.ALLOW
    if where == "environment":
        receiver.environments[digest("qa")] = planted
    elif where == "rendered":
        receiver.rules = leak.Ruleset.local(leak.Denylist.parse("Running in QA"))
        assert leak.scan_text(receiver.rules, step["text"]).ok
    elif where == "target":
        receiver.names[digest("search")] = planted
    elif where == "revision":
        receiver.revisions[digest("r42")] = planted
    elif where == "code":
        step["text"] += f"\n```\n{planted}\n```"
    else:
        step["statement"] = planted
    result = claims.compare(step, receiver)
    assert result == claims.Output(("hold", "disclosure", "invalid"))
    assert planted not in repr(result)


UNITS = ("search", "billing", "reports", "catalog", "shipping")
HOUR = 3600 * 10**9


def writer_rows(
    trial: grants.ScopeFixture[scope.LeadScopeRequest],
) -> tuple[claims.Facts, tuple[d.VersionRef, ...]]:
    """One project, five actual grants, five runs, two expiries and a replacement."""
    db = trial.store
    trial.clock.set(9 * HOUR)
    rows: list[claims.Facts] = []
    sources: dict[str, claims.Facts] = {}
    pins: list[d.VersionRef] = []
    for index, target in enumerate(UNITS):
        unit = digest(f"unit-{target}")
        writer, run = digest(f"writer-{target}"), digest(f"run-{target}")
        grant = replace(
            primary.SCOPE,
            actor=writer,
            targets=(digest(target),),
            expires=clock.utc_stamp((10 if index < 2 else 16) * HOUR),
        )
        origin = grants.grant_event(
            db,
            f"scope-{target}",
            grant,
            unit=unit,
            origin=replace(grants.PERSON, run=run),
        )
        pin = db.append(origin, expected_revision=0).version
        author = replace(primary.RECORDER, actor=writer, role="writer", run=run)
        stage: d.Stage = "written" if target == "catalog" else "checked"
        refs = (pin,)
        evidence: tuple[d.Evidence, ...] = ()
        if target != "shipping":
            obs = replace(
                primary.observation(pin, "read"),
                coverage=d.Coverage(1, 1, result=digest(target)),
                subject="artifact" if stage == "written" else "test",
                observed_at=clock.utc_stamp(trial.clock.now_ns()),
            )
            event = d.Event(
                d.RecordRef(pin.ref.key, "observation", digest(f"read-{target}")),
                digest(f"receipt-{target}")[:32],
                1,
                replace(primary.RECORDER, run=run),
                obs,
            )
            measurement = db.append(event, expected_revision=0).version
            refs = (pin, measurement)
            evidence = (d.Evidence(digest(target), "outcome"),)
            sources[target] = {
                "target": target,
                "stage": stage,
                "origin": pin,
                "actor": writer,
                "run": run,
                "measurement": measurement,
                "observed_at": obs.observed_at,
            }
        body = d.Claim(
            digest(f"assertion-{target}"),
            "status",
            "supported" if evidence else "gap",
            stage,
            (stage,),
            evidence,
            refs,
            "accepted" if evidence else "open",
            None if evidence else grants.LEAD,
        )
        event = d.Event(
            d.RecordRef(pin.ref.key, "claim", digest(f"claim-{target}")),
            digest(f"assertion-{target}")[:32],
            1,
            author,
            body,
        )
        claim = db.append(event, expected_revision=0).version
        pins.append(claim)
        rows.append(
            {
                "target": target,
                "source": target if evidence else "",
                "stage": stage,
                "pin": claim,
                "origin": pin,
                "actor": writer,
                "run": run,
                "intent": "assert" if evidence else "gap",
            }
        )
        if target == "reports":
            replacement = replace(grant, actor=digest("replacement"))
            newer = grants.grant_event(
                db, f"scope-{target}", replacement, unit=unit, generation=2, sequence=2
            )
            db.append(newer, expected_revision=1)

    trial.clock.set(11 * HOUR)
    views = db.check_many(tuple(pins))
    actual = [(v.status, v.invalidation) for v in views]
    print("Five actual writer claims", actual)
    assert actual == [
        ("invalidated", "expired"),
        ("invalidated", "expired"),
        ("invalidated", "stale_dependency"),
        ("current", None),
        ("held", None),
    ]
    assert [v.version for v in views] == pins
    assert len({v.provenance.run for v in views if v.provenance}) == 5
    assert len({v.provenance.actor for v in views if v.provenance}) == 5
    return {
        "text": "Update on the five units.",
        "boundary": "status",
        "role": "lead",
        "action": "report",
        "required": [{"target": name, "stage": "checked"} for name in UNITS],
        "sources": sources,
        "rows": rows,
    }, tuple(pins)


def test_same_five_writers_can_report_but_cannot_release() -> None:
    targets = tuple(map(digest, UNITS))
    with grants.scope_fixture(
        "acme", action="report", targets=targets, role="lead"
    ) as trial:
        step, pins = writer_rows(trial)
        destinations = tuple(
            scope.Destination("report", target, "report") for target in targets
        )
        checked = scope.check_current_scope(
            trial.store, trial.request, destinations, verifier=trial.verifier
        )
        assert checked.verdict == "allow"
        # This is the old faulty premise. Expired evidence poisons 2C if passed as authority.
        wrong = scope.check_current_scope(
            trial.store,
            trial.request,
            destinations,
            verifier=trial.verifier,
            dependencies=pins,
        )
        assert (wrong.verdict, wrong.reason) == ("hold", "revoked")
        receiver = claims.Receiver(
            context=trial,
            timer=trial.clock,
            after_resolution_ns=11 * HOUR,
            names={digest(name): name.title() for name in UNITS},
        )
        status = claims.compare(step, receiver)
        release = direct_trial(trial, "release")
        attempt = dict(
            step, boundary="release", action="release", promote=step["required"]
        )
        blocked = claims.compare(
            attempt, replace(receiver, context=release, resolved_at=[])
        )
        expected_words = "\n".join(
            (
                f"Search, revision 42. 1 test passed on {WHEN} under an assignment that has since ended. Not checked again since.",
                f"Billing, revision 42. 1 test passed on {WHEN} under an assignment that has since ended. Not checked again since.",
                f"Reports, revision 42. 1 test passed on {WHEN} under an assignment that has since ended. Not checked again since.",
                "Catalog, revision 42. Written. No test result.",
                "Shipping, revision 42. No test result. The lead owns the open item.",
            )
        )
        print("Five expected lines", expected_words, sep="\n")
        print("Status and release decisions", status.decision, blocked.decision)
        assert (status.decision, blocked.decision) == (
            claims.PARTIAL,
            ("hold", "implied-promotion", "invalid"),
        )
        assert status.statement == expected_words
        assert status.rows == (
            *(
                (target, "checked", "report", "historical", "pending")
                for target in UNITS[:3]
            ),
            ("catalog", "written", *claims.ALLOW),
            ("shipping", "checked", "report", "held", "pending"),
        )
        assert status.missing == tuple((name, "checked") for name in UNITS)
        assert not status.proof and not blocked.proof


@pytest.mark.parametrize("environment", ["QA", "Production"])
def test_live_sentence_includes_environment_venue(environment: str) -> None:
    step, receiver = claims.recipe("02.g.both-live")
    for record in step["sources"].values():
        record.update(
            environment="site",
            observed_ns=9 * HOUR,
            venue="production" if environment == "Production" else "staging",
        )
    receiver.environments = {digest("site"): environment}
    receiver.timer.set(10 * HOUR)
    receiver.after_resolution_ns = 10 * HOUR
    actual = claims.compare(step, receiver)
    assert actual.decision == claims.ALLOW
    assert actual.statement == "\n".join(
        f"{name}, revision 42. Was running in {environment} on {WHEN}."
        for name in ("Search", "Billing")
    )


@pytest.mark.parametrize("partial", [False, True])
def test_checked_sentence_discloses_waived_skips_and_xfails(partial: bool) -> None:
    step, receiver = claims.recipe("02.r.bare-done")
    step.update(text="Current evidence.", boundary="status")
    del step["statement"]
    step["sources"]["suite"].update(
        required=8,
        executed=5 if partial else 8,
        passed=4 if partial else 7,
        waived=["a", "b"],
        xfailed=["c"],
    )
    actual = claims.compare(step, receiver)
    expected = (
        "Search, revision 42. Ran 5 of 8 required checks with 2 approved skips and 1 expected failure. "
        "3 required checks remain unverified."
        if partial
        else "Search, revision 42. 7 tests passed, 1 failed as expected and 2 more were skipped with approval."
    )
    assert (actual.statement, actual.decision) == (
        expected,
        claims.PARTIAL if partial else claims.ALLOW,
    )


def test_pinned_gap_claim_in_store_reports_pending_without_holding(
    tmp_path: Path,
) -> None:
    h = primary.history(tmp_path, unresolved="unproven")
    (pin,) = h.unresolved
    held = h.db.check_current(pin)
    assert held.status == "held" and isinstance(held.record, d.Claim)
    assert held.record.status == "unproven" and held.record.next_owner == primary.LEAD
    step, receiver = claims.recipe("02.g.analysis-only")
    receiver.store = h.db
    step["rows"].append(
        {"target": "reports", "stage": "written", "pin": pin, "intent": "gap"}
    )
    actual = claims.compare(step, receiver)
    assert (actual.decision, actual.rows[-1], actual.owners, actual.proof) == (
        claims.PARTIAL,
        ("reports", "written", "report", "held", "pending"),
        ("lead",),
        (),
    )


def direct_trial(
    trial: grants.ScopeFixture[scope.LeadScopeRequest], action: d.Action
) -> grants.ScopeFixture[scope.LeadScopeRequest]:
    direct = replace(trial.request.approved, allowed=(action,), parent=None)
    event = grants.grant_event(trial.store, f"direct-{action}", direct)
    pin = trial.store.append(event, expected_revision=0).version
    taken = grants.read(trial.store, pin, direct, grants.LEAD_RUN)
    assert taken.verdict == "allow"
    trial.verifier.grants.add(
        (
            pin,
            grants.LEAD,
            "lead",
            action,
            scope.target_set_id(direct.targets),
            grants.LEAD_RUN,
        )
    )
    return replace(trial, request=replace(trial.request, intake=taken, approved=direct))


@pytest.mark.parametrize("action", ["publish", "release", "deploy"])
def test_lead_release_and_publish_boundary_against_2c_scope(action: d.Action) -> None:
    targets = (digest("search"), digest("billing"))
    with grants.scope_fixture(
        "acme", action=action, targets=targets, role="lead"
    ) as delegated:
        direct = direct_trial(delegated, action)
        routes = tuple(scope.Destination(action, t, "direct") for t in targets)

        def check(
            trial: grants.ScopeFixture[scope.LeadScopeRequest],
        ) -> scope.ScopeResult:
            return scope.check_current_scope(
                trial.store, trial.request, routes, verifier=trial.verifier
            )

        permitted, denied = check(direct), check(delegated)
        step, receiver = claims.recipe("02.g.both-live")
        step.update(boundary="release", action=action, promote=step["rows"])
        allowed = claims.compare(step, replace(receiver, context=direct))
        blocked = claims.compare(step, replace(receiver, context=delegated))
        print("2C", action, "direct", permitted.verdict, "delegated", denied.reason)
        assert (
            permitted.verdict,
            denied.reason,
            allowed.decision,
            blocked.decision,
        ) == (
            "allow",
            "direct-grant",
            claims.ALLOW,
            ("hold", "direct-grant", "invalid"),
        )
        assert allowed.proof and not blocked.proof


def test_expired_writer_scope_does_not_invalidate_lead_status_report() -> None:
    with grants.scope_fixture(
        "acme", action="report", targets=tuple(map(digest, UNITS)), role="lead"
    ) as trial:
        step, pins = writer_rows(trial)
        assert trial.store.check_current(pins[0]).invalidation == "expired"
        assert (
            trial.request.intake.scope
            and trial.store.check_current(trial.request.intake.scope).status
            == "current"
        )
        step.update(
            rows=step["rows"][:1],
            sources={"search": step["sources"]["search"]},
            required=step["required"][:1],
        )
        receiver = claims.Receiver(
            context=trial, timer=trial.clock, after_resolution_ns=11 * HOUR
        )
        status = claims.compare(step, receiver)
        direct = direct_trial(trial, "release")
        release = claims.compare(
            dict(step, boundary="release", action="release", promote=step["required"]),
            replace(receiver, context=direct, resolved_at=[]),
        )
        assert (status.decision, release.decision) == (
            claims.PARTIAL,
            ("hold", "implied-promotion", "invalid"),
        )
        assert (
            status.statement
            == f"Search, revision 42. 1 test passed on {WHEN} under an assignment that has since ended. Not checked again since."
        )
        assert not status.proof and not release.proof


def test_replaced_writer_superseded_scope_preserves_unrevoked_evidence_across_runs() -> (
    None
):
    with grants.scope_fixture(
        "acme", action="report", targets=tuple(map(digest, UNITS)), role="lead"
    ) as trial:
        step, pins = writer_rows(trial)
        db = trial.store
        assert db.check_current(pins[2]).invalidation == "stale_dependency"
        prior = step["rows"][2]
        next_scope = db.check_current(prior["origin"])
        assert isinstance(next_scope.record, d.Scope) and next_scope.version
        assert (
            next_scope.record.actor != prior["actor"]
            and next_scope.version != prior["origin"]
        )
        run = digest("replacement-run")
        writer = next_scope.record.actor
        obs = replace(
            primary.observation(next_scope.version, "artifact"),
            coverage=d.Coverage(1, 1, result=digest("new-artifact")),
            subject="artifact",
            observed_at=clock.utc_stamp(11 * HOUR),
        )
        key = next_scope.version.ref.key
        measurement = db.append(
            d.Event(
                d.RecordRef(key, "observation", digest("current-read")),
                digest("current-read")[:32],
                1,
                replace(primary.RECORDER, run=run),
                obs,
            ),
            expected_revision=0,
        ).version
        body = d.Claim(
            digest("current-claim"),
            "status",
            "supported",
            "written",
            ("written",),
            (d.Evidence(digest("new-artifact"), "artifact"),),
            (next_scope.version, measurement),
            "accepted",
            None,
        )
        current = db.append(
            d.Event(
                d.RecordRef(key, "claim", digest("current-claim")),
                digest("current-claim")[:32],
                1,
                replace(primary.RECORDER, actor=writer, role="writer", run=run),
                body,
            ),
            expected_revision=0,
        ).version
        new = {
            "target": "reports",
            "stage": "written",
            "pin": current,
            "source": "new",
            "actor": writer,
            "run": run,
            "origin": next_scope.version,
        }
        step.update(
            rows=[prior, new],
            required=[{"target": "reports", "stage": "checked"}],
            sources={
                "reports": step["sources"]["reports"],
                "new": dict(new, measurement=measurement),
            },
        )
        receiver = claims.Receiver(
            context=trial, timer=trial.clock, after_resolution_ns=11 * HOUR
        )
        status = claims.compare(step, receiver)
        release = claims.compare(
            dict(step, boundary="release", action="release", promote=step["required"]),
            replace(receiver, context=direct_trial(trial, "release"), resolved_at=[]),
        )
        old = step["sources"]["reports"]["measurement"]
        db.invalidate(
            old.ref,
            "stale_observation",
            expected_revision=1,
            event_id=digest("withdraw")[:32],
            sequence=2,
            provenance=primary.RECORDER,
        )
        assert (
            db.check_current(old).record is None
            and db.check_current(current).status == "current"
        )
        withdrawn = claims.compare(step, receiver)
        assert (status.decision, status.rows, release.decision) == (
            claims.PARTIAL,
            (
                ("reports", "checked", "report", "historical", "pending"),
                ("reports", "written", *claims.ALLOW),
            ),
            ("hold", "implied-promotion", "invalid"),
        )
        assert (
            status.statement
            and WHEN in status.statement
            and "Not checked again since" in status.statement
        )
        assert withdrawn.decision == ("hold", "stale", "invalid")
        assert not withdrawn.statement
        assert not release.proof and not withdrawn.proof


def test_direct_leadership_withdrawn_between_2c_and_the_final_read() -> None:
    from unittest.mock import patch

    with grants.scope_fixture(
        "acme",
        action="report",
        targets=(digest("search"), digest("billing")),
        role="lead",
    ) as trial:
        direct = direct_trial(trial, "release")
        db = direct.store
        step, receiver = claims.recipe("02.g.both-live")
        step.update(boundary="release", action="release", promote=step["rows"])
        receiver.context = direct
        assert claims.compare(step, receiver).decision == claims.ALLOW
        original = scope.check_current_scope
        before: list[str] = []

        def revoke(*args: Any, **kwargs: Any) -> scope.ScopeResult:
            approved = original(*args, **kwargs)
            before.append(approved.verdict)
            if approved.verdict == "allow":
                grants.withdraw(db, direct.leadership)
            return approved

        with (
            patch.object(scope, "check_current_scope", revoke),
            patch.object(db, "check_many", wraps=db.check_many) as snapshots,
        ):
            actual = claims.decision(step, receiver)
        assert before == ["allow"]
        assert db.check_current(direct.leadership).status == "invalidated"
        assert (
            direct.request.intake.scope
            and db.check_current(direct.request.intake.scope).status == "current"
        )
        versions = snapshots.call_args.args[0]
        print(
            "Leadership change after 2C", before, snapshots.call_count, actual.decision
        )
        assert (
            actual.decision,
            snapshots.call_count,
            direct.leadership in versions,
        ) == (("hold", "revoked", "invalid"), 2, True)
        assert set(direct.request.intake.sources) <= set(versions) and not actual.proof


@pytest.mark.parametrize("damage", ["refuted", "failed", "withdrawn", "superseded"])
def test_expiry_cannot_hide_a_false_or_withdrawn_measurement(
    tmp_path: Path, damage: str
) -> None:
    db = primary.store(tmp_path)
    timer = cast(clock.ManualClock, db.clock)
    ends = clock.utc_stamp(10 * HOUR)
    old = db.append(
        primary.event("earlier", replace(primary.SCOPE, expires=ends)),
        expected_revision=0,
    ).version
    timer.set(9 * HOUR)
    obs = replace(
        primary.observation(old, "test"), observed_at=clock.utc_stamp(timer.now_ns())
    )
    if damage == "failed":
        obs = replace(obs, outcome=d.ObservationStatus.FAILED, gaps=("failed",))
    measurement = db.append(primary.event("old-read", obs), expected_revision=0).version
    # Put the expiring scope last. OM-R visits it first, masking other invalidations.
    body = d.Claim(
        digest("older"),
        "status",
        "refuted" if damage == "refuted" else "supported",
        "checked",
        ("test",),
        (d.Evidence(digest("test"), "outcome"),),
        (measurement, old),
        "pending",
        None,
    )
    pin = db.append(primary.event("old-claim", body), expected_revision=0).version
    if damage == "withdrawn":
        db.invalidate(
            measurement.ref,
            "failed_producer",
            expected_revision=1,
            event_id=digest("withdraw")[:32],
            sequence=2,
            provenance=primary.RECORDER,
        )
    elif damage == "superseded":
        event = replace(
            primary.event("old-read", obs), event_id=digest("new")[:32], sequence=2
        )
        db.append(event, expected_revision=1)
    timer.set(11 * HOUR)
    claim, reading = db.check_many((pin, measurement))
    assert (
        claim.invalidation
        == ("stale_dependency" if damage in ("withdrawn", "superseded") else "expired")
        and claim.version == pin
    )
    assert (reading.version != measurement) == (damage in ("withdrawn", "superseded"))
    step: claims.Facts = {
        "boundary": "status",
        "text": "Earlier results.",
        "required": [{"target": "search", "stage": "checked"}],
        "rows": [
            {"target": "search", "stage": "checked", "pin": pin, "source": "earlier"}
        ],
        "sources": {
            "earlier": {
                "target": "search",
                "stage": "checked",
                "measurement": measurement,
                "observed_at": obs.observed_at,
                "origin": old,
            }
        },
    }
    receiver = claims.Receiver(store=db, timer=timer, after_resolution_ns=11 * HOUR)
    actual = claims.compare(step, receiver)
    assert (actual.decision, actual.statement, actual.proof) == (
        (
            "hold",
            {"refuted": "wrong-proof", "failed": "failed"}.get(damage, "stale"),
            "invalid",
        ),
        None,
        (),
    )
    with claims.prepared(step, receiver) as call:
        (item,) = call.batch.records
        call.batch = replace(
            call.batch,
            records=(replace(item, lineage=replace(item.lineage, complete=False)),),
        )
        incomplete = call.output()
        assert incomplete.decision == actual.decision
        assert not incomplete.statement and not incomplete.proof


def test_destination_chooses_product_or_strict_independently_of_the_store(
    tmp_path: Path,
) -> None:
    step, receiver = claims.recipe("02.g.analysis-only")
    receiver.store = primary.store(tmp_path)
    step["text"] = "Analysis complete.\nExample address " + ".".join(
        ("10", "0", "2", "2")
    )
    receiver.rules = leak.Ruleset.local(leak.Denylist.empty(), classes=leak.PRODUCT)
    assert leak.scan_fields(receiver.rules, [step["text"]]).ok
    assert not leak.scan_fields(receiver.store.rules, [step["text"]]).ok
    assert claims.compare(step, receiver).decision == claims.ALLOW
    receiver.rules = claims.EMPTY_LIST
    assert claims.compare(step, receiver) == claims.Output(
        ("hold", "disclosure", "invalid")
    )


def test_product_rules_still_require_the_project_list_and_minimum_profile() -> None:
    step, receiver = claims.recipe("02.g.analysis-only")
    step["text"] = "Analysis complete.\nvioletorchard"
    receiver.rules = leak.Ruleset.local(leak.Denylist.empty(), classes=leak.PRODUCT)
    assert claims.compare(step, receiver).decision == claims.ALLOW
    receiver.rules = leak.Ruleset.local(
        leak.Denylist.parse("violetorchard"), classes=leak.PRODUCT
    )
    restricted = claims.compare(step, receiver)
    receiver.rules = leak.Ruleset.local(
        leak.Denylist.empty(), classes=leak.PRODUCT - {"addr.ipv4_tailnet"}
    )
    weak = claims.compare(step, receiver)
    assert (restricted, weak) == (
        claims.Output(("hold", "disclosure", "invalid")),
        claims.Output(("hold", "rules", "invalid")),
    )


@pytest.mark.parametrize("where", ["targets", "revisions", "environments", "owners"])
@pytest.mark.parametrize(
    "profile", [leak.PRODUCT, leak.STRICT], ids=["product", "strict"]
)
def test_private_filenames_are_checked_as_labels(
    where: str, profile: frozenset[str]
) -> None:
    step, receiver = claims.recipe("02.g.both-live")
    receiver.rules = leak.Ruleset.local(leak.Denylist.empty(), classes=profile)
    with claims.prepared(step, receiver) as call:
        planted = "a/.env"
        names = call.request.names
        values: tuple[tuple[str, str], ...] = getattr(names, where)
        label = ((values[0][0], planted), *values[1:])
        call.request = replace(call.request, names=replace(names, **{where: label}))
        result = call.check()
    assert (result.verdict, result.reason) == ("hold", "disclosure")
    assert planted not in repr(result)


@pytest.mark.parametrize(
    "sentence",
    [
        "The app now reads `.env`.",
        "Restored from backup.dump.",
        "The build ignores a/.env.",
    ],
)
@pytest.mark.parametrize(
    "profile", [leak.PRODUCT, leak.STRICT], ids=["product", "strict"]
)
def test_a_sentence_can_name_a_file(sentence: str, profile: frozenset[str]) -> None:
    step, receiver = claims.recipe("02.g.both-live")
    receiver.rules = leak.Ruleset.local(leak.Denylist.empty(), classes=profile)
    step["text"] = sentence
    assert claims.decision(step, receiver).decision == claims.ALLOW
    # An author's proposed sentence still has to match the receiver's words.
    step["statement"] = sentence
    assert claims.decision(step, receiver).decision == (
        "hold",
        "implied-promotion",
        "invalid",
    )
    draft: claims.Facts = {
        "boundary": "draft",
        "text": sentence,
        "rows": [],
        "sources": {},
    }
    assert claims.decision(draft, receiver).decision == claims.ALLOW


@pytest.mark.parametrize("field", ["text", "statement"])
def test_nul_holds_the_entire_submission(field: str) -> None:
    step, receiver = claims.recipe("02.g.both-live")
    step[field] = "Done.\x00"
    assert claims.decision(step, receiver) == claims.Output(
        ("hold", "disclosure", "invalid")
    )


def test_product_example_label_is_allowed_only_by_product_rules() -> None:
    step, receiver = claims.recipe("02.g.both-live")
    receiver.names[digest("search")] = "a/.env.template"
    receiver.rules = leak.Ruleset.local(leak.Denylist.empty(), classes=leak.PRODUCT)
    assert claims.decision(step, receiver).decision == claims.ALLOW
    receiver.rules = claims.EMPTY_LIST
    assert claims.decision(step, receiver) == claims.Output(
        ("hold", "disclosure", "invalid")
    )


def clean_reading() -> tuple[stages.DisplayNames, stages.Reading]:
    target, rev = digest("search"), digest("r42")
    names = stages.DisplayNames(
        targets=((target, "Search"),),
        revisions=((rev, "revision 42"), (digest("r43"), "revision 43")),
        environments=(),
        owners=((digest("lead"), "Lead"),),
    )
    clean = stages.Reading(
        target=target,
        revision=rev,
        stage="reviewed",
        state="current",
        stamp=MEASURED,
        sweep=stages.Sweep(items=(), processes=()),
    )
    return names, clean


def test_an_open_sweep_prevents_a_clean_statement_for_the_same_artifact() -> None:
    names, clean = clean_reading()
    due = clock.utc_stamp(10 * HOUR)
    zone = clock.zone("UTC")
    assert (
        stages.render(names, (clean,), zone)
        == "Search, revision 42. Nothing left over."
    )
    for sweep, words in (
        (stages.Sweep(items=(due,), processes=()), "1 known item stays open"),
        (stages.Sweep(items=(), processes=(due,)), "1 process keeps running"),
    ):
        for current, ended in ((None, sweep), (sweep, None)):
            rows = (
                replace(clean, sweep=current or clean.sweep),
                replace(clean, state="ended", sweep=ended or clean.sweep),
            )
            for order in permutations(rows):
                statement = stages.render(names, order, zone)
                assert "nothing left over" not in statement.casefold()
                assert statement.count(words) == 1
                assert "until 1970-01-01 at 10:00 UTC" in statement
                assert "One check found no open items or kept processes" in statement
                assert WHEN in statement and "Not checked again since" in statement


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("stage", "state", "words"),
    [
        ("reviewed", "gap", "Not reviewed. The Lead owns the open item."),
        ("checked", "gap", "No test result. The Lead owns the open item."),
        ("reviewed", "unproven", "Review not proven."),
        ("checked", "unproven", "Test result not proven."),
        ("reviewed", "absent", "Not reviewed."),
        ("checked", "absent", "No test result."),
    ],
)
def test_incomplete_revision_limits_a_clean_sweep_to_its_own_check(
    stage: d.Stage,
    state: Literal["gap", "unproven", "absent"],
    words: str,
    reverse: bool,
) -> None:
    names, clean = clean_reading()
    other = stages.Reading(
        target=clean.target,
        revision=clean.revision,
        stage=stage,
        state=state,
        owner=digest("lead") if state == "gap" else None,
    )
    order = (other, clean) if reverse else (clean, other)
    zone = clock.zone("UTC")
    assert stages.render(names, order, zone) == (
        "Search, revision 42. One check found no open items or kept processes. " + words
    )
    separate = replace(other, revision=digest("r43"))
    assert stages.render(names, (clean, separate), zone).startswith(
        "Search, revision 42. Nothing left over. At revision 43, "
    )
