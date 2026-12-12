"""An inert activity source, transport and evidence for the group consumer."""

import datetime as dt
import hashlib
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from typing import Any, Literal
from unittest.mock import patch

import pytest

from harness_agentd import watch_group as g
from harness_agentd.watch_group import Item, Page, Window
from harness_core import clock, files, leak, matrix, paths
from harness_core import decisions as d
from harness_core.checks import assignment, intake, scope, watch
from harness_core.checks import premise as p
from harness_core.decisions import database
from harness_core.errors import HarnessError


def ref(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass
class Activity:
    """Return scripted pages by cursor. A consuming read is observable even on error."""

    pages: dict[int, Page | None]
    consuming: bool = False
    observer: Callable[[], None] | None = None
    reads: list[tuple[Window, int]] = field(default_factory=list[tuple[Window, int]])

    def read(self, window: Window, *, limit: int) -> Page | None:
        if self.observer:
            self.observer()
        self.reads.append((window, limit))
        assert not self.consuming, "consuming source was opened"
        return self.pages[window.after]


def feed(count: int, *, page_size: int = 20) -> tuple[Window, Activity]:
    # The checkpoint starts above zero. Positions can be sparse after local filtering.
    start = 13
    window = Window(
        ref("writer"),
        ref("environment"),
        ref("writer-run"),
        start,
        start + 2 * count,
        ref("tenant"),
        ref("acme"),
        ref("group"),
    )
    pages: dict[int, Page | None] = {}
    for base in range(0, max(count, 1), page_size):
        cut = min(count, base + page_size)
        items = tuple(
            Item(
                start + 2 * (i + 1),
                ref(str(i)),
                1,
                ref(f"source-{i}"),
                True,
                True,
                True,
                True,
                False,
                True,
                "progress",
                f"fact {i}",
            )
            for i in range(base, cut)
        )
        after = start + 2 * base
        pages[after] = Page(
            replace(window, after=after),
            items,
            start + 2 * cut,
            cut < count,
            cut - base,
        )
    return window, Activity(pages)


# Local work ceiling: longest observed span 155 × 2 headroom, rounded up
# to whole 20-item pages. Two pages bound one continuation slice.
# A smaller profile checks that the receiver honors its configuration.
WINDOWS = (
    # items, page size, page budget, calls, acknowledged items, capped windows
    (0, 20, 16, 0, 0, 0),
    (19, 20, 16, 1, 19, 0),
    (20, 20, 16, 1, 20, 0),
    (21, 20, 16, 2, 21, 0),
    (39, 20, 16, 2, 39, 0),
    (40, 20, 16, 2, 40, 0),
    (41, 20, 16, 3, 41, 0),
    (118, 20, 16, 6, 118, 0),
    (132, 20, 16, 7, 132, 0),
    (155, 20, 16, 8, 155, 0),
    (240, 20, 16, 12, 240, 0),
    (241, 20, 16, 13, 241, 0),
    (261, 20, 16, 14, 261, 0),
    (300, 20, 16, 15, 300, 0),
    (319, 20, 16, 16, 319, 0),
    (320, 20, 16, 16, 320, 0),
    (321, 20, 16, 16, 320, 1),
    (7, 3, 1, 1, 3, 1),
    (7, 3, 2, 2, 6, 1),
)


def assert_window(
    source: Activity,
    bounds: Window,
    *,
    page_size: int,
    calls: int,
    covered: int,
    capped: int,
    cursor: int,
    cap_count: int,
    gap: bool,
) -> None:
    assert len(source.reads) == calls, "wrong activity call count"
    assert all(0 < limit <= page_size for _, limit in source.reads)
    if calls:
        assert source.reads[0][0] == bounds
    for (prior, _), (current, _) in zip(source.reads, source.reads[1:], strict=False):
        page = source.pages[prior.after]
        assert page and page.has_more
        assert current == replace(bounds, after=page.next_position)
    assert cursor == bounds.after + 2 * covered, "cursor crossed unseen evidence"
    assert cap_count == capped, "lost capped window"
    assert gap is bool(capped), "unreported remainder"


@pytest.mark.parametrize(
    ("size", "page_size", "budget", "calls", "covered", "capped"), WINDOWS
)
def test_scripted_activity_has_the_required_remainder(
    size: int, page_size: int, budget: int, calls: int, covered: int, capped: int
) -> None:
    bounds, source = feed(size, page_size=page_size)
    # Inspect the supplied pages, including the page the consumer must never read.
    pages = [p for p in source.pages.values() if p and size]
    assert sum(len(p.items) for p in pages) == size
    assert len(pages[:budget]) == calls
    assert sum(len(p.items) for p in pages[:budget]) == covered
    if size:
        assert pages[calls - 1].has_more is bool(capped)
        assert pages[-1].next_position == bounds.through
    else:
        assert bounds.after == bounds.through
    result = g.read_activity(
        source, bounds, g.WatchBudget(page_size=page_size, pages=budget)
    )
    assert result.cursor
    assert_window(
        source,
        bounds,
        page_size=page_size,
        calls=calls,
        covered=covered,
        capped=capped,
        cursor=result.cursor.position,
        cap_count=int(result.capped),
        gap=bool(result.gaps),
    )
    assert len(result.facts) == covered == result.tool_bytes
    assert (result.continuation is not None) == bool(capped)


def test_source_records_attempt_before_refusal() -> None:
    window, source = feed(1)
    source.consuming = True
    with pytest.raises(AssertionError, match="consuming source"):
        source.read(window, limit=1)
    assert source.reads == [(window, 1)]


@dataclass
class Transport:
    """Observe bytes at the transfer boundary, including failed attempts."""

    attempts: list[bytes] = field(default_factory=list[bytes])
    lose_ack: bool = False

    def send(self, packet: bytes) -> None:
        self.attempts.append(packet)
        if self.lose_ack:
            raise TimeoutError("acknowledgement lost")

    def assert_private(self) -> None:
        assert sum(map(len, self.attempts)) == 0, "unauthorized bytes at transport"
        assert not self.attempts, "unexpected empty transfer"


def test_failed_transport_still_counts_bytes() -> None:
    sent = Transport(lose_ack=True)
    with pytest.raises(TimeoutError):
        sent.send(b"cleared")
    assert sent.attempts == [b"cleared"]


def assert_unlocked(lock: Path) -> None:
    with files.exclusive_lock(lock, timeout_s=0):
        pass


@pytest.mark.parametrize("name", ["project", "projection"])
def test_callback_detects_lock_held_by_caller(tmp_path: Path, name: str) -> None:
    lock = tmp_path / name
    with files.exclusive_lock(lock, timeout_s=1):
        with pytest.raises(HarnessError) as fault:
            assert_unlocked(lock)
        assert fault.value.code == "state_lock_reentrant"
    assert_unlocked(lock)


def test_packet_denial_in_last_field_and_on_wire() -> None:
    blocked = "private" + "fixture"
    rules = leak.Ruleset.local(leak.Denylist.parse(blocked))
    assert (
        rules.has_denylist and leak.Ruleset.local(leak.Denylist.parse("")).has_denylist
    )
    assert not leak.Ruleset.local().has_denylist
    permitted = {"source": ref("source"), "facts": ["observed", "contrary"]}
    assert leak.scan_fields(rules, permitted).ok
    fields = {**permitted, "last": blocked}
    assert not leak.scan_fields(rules, fields).ok
    wire = json.dumps(fields).encode()
    assert not leak.scan_text(rules, wire).ok


@dataclass(frozen=True)
class FileFact:
    path: str
    owner: str | None
    content: bytes
    tracked: bool
    generated: bool = False


def snapshots() -> tuple[tuple[FileFact, ...], tuple[FileFact, ...]]:
    tracked = FileFact("one.py", ref("writer"), b"before", True)
    removed = replace(tracked, path="two.py")
    adjacent = replace(tracked, path="three.py", owner=ref("other"))
    changed = replace(tracked, content=b"change")
    return (tracked, removed, adjacent), (
        changed,
        replace(adjacent, content=b"edited"),
        replace(changed, path="four.py", tracked=False),
        replace(changed, path="five.py", generated=True),
    )


def test_inventory_contains_same_size_edits_and_unrelated_work() -> None:
    before, after = snapshots()
    assert len(before[0].content) == len(after[0].content)
    assert before[0].content != after[0].content
    assert before[2].content != after[1].content
    assert before[2].owner != before[0].owner
    assert before[1].path not in {f.path for f in after}
    assert not after[2].tracked and after[3].generated


# 29,836 string units for 41 items suggests roughly 182 tokens per item
# at four units per token. These synthetic meter readings include framing.
# The consumer must use the meter, never this estimate for a real packet.
METER_CASES = (
    # name, configured allowance, observed, warning required, overflow
    ("input", 4096, 3276, False, False),
    ("input", 4096, 3277, True, False),
    ("input", 4096, 3278, True, False),
    ("input", 4096, 4095, True, False),
    ("input", 4096, 4096, True, False),
    ("input", 4096, 4097, True, True),
    ("output", 768, 614, False, False),
    ("output", 768, 615, True, False),
    ("output", 768, 616, True, False),
    ("output", 768, 767, True, False),
    ("output", 768, 768, True, False),
    ("output", 768, 769, True, True),
    ("pages", 16, 12, False, False),
    ("pages", 16, 13, True, False),
    ("pages", 16, 14, True, False),
    ("pages", 16, 15, True, False),
    ("pages", 16, 16, True, False),
    ("pages", 16, 17, True, True),
    ("input", 20, 16, True, False),
    ("output", 10, 8, True, False),
    ("pages", 5, 4, True, False),
)


@pytest.mark.parametrize(
    ("name", "allowance", "observed", "warn", "overflow"), METER_CASES
)
def test_budget_vectors(
    name: str, allowance: int, observed: int, warn: bool, overflow: bool
) -> None:
    if name == "input":
        cost = g.Cost(input_estimate=g.measure("🧭" * (observed * 2)))
        budget = g.WatchBudget(packet=allowance)
    elif name == "output":
        cost = g.Cost(usage=g.Usage(output=observed))
        budget = g.WatchBudget(reply=allowance)
        name = "reply"
    else:
        cost = g.Cost(pages=observed)
        budget = g.WatchBudget(pages=allowance)
    assert (name in cost.warnings(budget)) is warn
    assert (name in cost.overruns(budget)) is overflow


def test_continuation_after_the_local_ceiling() -> None:
    window, source = feed(321)
    pages = tuple(p for p in source.pages.values() if p)
    assert len(pages) == 17 and pages[15].has_more
    cursor = pages[15].next_position
    assert cursor < window.through
    resume = replace(window, after=cursor)
    last = source.read(resume, limit=20)
    assert last and last.window == resume
    assert len(last.items) == 1 and last.items[0].position > cursor
    assert last.next_position == window.through and not last.has_more
    assert source.reads == [(resume, 20)]


TENANT, GROUP, FLOW, ENV, RELEASE, LEAD, TARGET, BASE = map(
    ref,
    ("tenant", "group", "workflow", "environment", "release", "lead", "target", "base"),
)
LEAD_RUN = ref("lead-run")
ROOT = d.Provenance(
    "person", ref("record"), ref("source"), ref("owner"), "person", LEAD_RUN
)
RECORDER = d.Provenance(
    "recorder", ref("capture"), ref("bytes"), ref("reader"), "recorder", LEAD_RUN
)
READ = scope.target_set_id((TARGET,))
type Answer = Literal["CONFIRMED", "REFUTED", "UNPROVEN"]


def execution(
    name: str = "watcher", provider: str = "b", model: str = "b"
) -> watch.Execution:
    return watch.Execution(
        watch.Identity(ref(name), ref(provider), ref(model), True),
        ref(name + "-context"),
        1,
        READ,
        ref("effort"),
        True,
        ENV,
        "local",
        "private",
    )


def eligible(run: watch.Execution, *, fresh: bool = False) -> watch.Candidate:
    return watch.Candidate(
        execution=run,
        role="watcher",
        approved=True,
        available=True,
        within_budget=True,
        visible=True,
        controlled=True,
        fresh=fresh,
    )


def answer(q: watch.Challenge, status: Answer = "CONFIRMED") -> watch.Verdict:
    missing = status == "UNPROVEN"
    return watch.Verdict(
        q.actor.premise,
        q.generation,
        q.revision,
        status,
        "HIGH",
        "Possible repeat",
        q.anchors[int(missing)],
        "Two callers read",
        "Compare the receipts",
        "No second receipt" if missing else None,
    )


def room_store(
    home: Path, project_id: str, timer: clock.ManualClock
) -> d.DecisionStore:
    return d.DecisionStore(
        paths.resolve({"HOME": str(home)}),
        TENANT,
        project_id,
        clock=timer,
        tz=dt.UTC,
        denylist=leak.Denylist.parse("privatefixture"),
    )


class Room:
    """One real project with distinct roles, grants, slots and decision heads."""

    def __init__(
        self,
        home: Path,
        project: str = "acme",
        *,
        routine: bool = False,
        run: watch.Execution | None = None,
    ):
        self.timer = clock.ManualClock(0)
        self.store = room_store(home, ref(project), self.timer)
        self.lead = d.Scope(
            1,
            FLOW,
            LEAD,
            "lead",
            LEAD,
            ("assign", "send", "verify", "approve_unit"),
            (self.store.project,),
            (),
            (),
            clock.utc_stamp(86400 * 10**9),
        )
        self.leadership = self.grant("lead", self.lead, self.store.project, ROOT)
        self.routes = assignment.RouteConfig.from_dict(
            {
                "version": 1,
                "bindings": [
                    {
                        "tenant": TENANT,
                        "environment": ENV,
                        "project": self.store.project,
                        "lead": LEAD,
                        "deputy": None,
                        "generation": 1,
                        "leadership": self.leadership.to_dict(),
                        "source_digest": ROOT.source_digest,
                    }
                ],
            }
        )
        self.allowed: set[tuple[d.VersionRef, str, d.Role, d.Action, str, str]] = set()
        self.run = run or execution()
        self.changes: tuple[g.FileChange, ...] = (
            g.FileChange("one.py", ref("writer"), b"before", b"change"),
        )
        self.writer = self.setup("writer", "writer", "edit")
        self.action = g.Action(
            self.writer, (scope.Destination("edit", TARGET, "direct"),)
        )
        self.subject = self.challenge(self.writer, routine=routine)
        self.watcher = self.setup("watcher", "watcher", "watch")
        self.batch = g.Batch(
            request=self.watcher,
            destinations=(scope.Destination("watch", TARGET, "direct"),),
            subjects=(self.subject,),
            candidates=(eligible(self.run),),
            current=self.run,
            advisory=routine,
        )
        self.transport = Sender(self.run, (answer(self.subject.question),))
        self.captures = 0

    def grant(
        self, name: str, body: d.Scope, unit: str, origin: d.Provenance
    ) -> d.VersionRef:
        key = d.DecisionKey(
            TENANT, self.store.project, unit, body.allowed[0], 1, ref(name + " input")
        )
        event = d.Event(
            d.RecordRef(key, "scope", ref(name)), ref(name)[:32], 1, origin, body
        )
        return self.store.append(event, expected_revision=0).version

    def verify(
        self,
        scope: d.VersionRef,
        *,
        actor: str,
        role: d.Role,
        action: d.Action,
        target: str,
        run: str,
    ) -> bool:
        return (
            scope.ref.kind == "scope"
            and (scope, actor, role, action, target, run) in self.allowed
        )

    def permit(
        self,
        req: assignment.Request,
        evidence: assignment.Reconciliation | None = None,
        *,
        slot: d.VersionRef | None = None,
    ) -> None:
        intent = assignment.assignment_intent(req, evidence=evidence, slot=slot)
        assert isinstance(intent, assignment.AssignmentIntent)
        self.allowed.add(
            (
                intent.binding.leadership,
                req.actor,
                req.actor_role,
                intent.action,
                intent.target,
                req.run,
            )
        )

    def setup(
        self,
        name: str,
        role: Literal["writer", "watcher", "reviewer"],
        action: d.Action,
        *,
        previous_revision: int = 0,
        group: str = GROUP,
    ) -> scope.ScopeRequest:
        unit = ref(name + " unit")
        actor = self.run.identity.actor if role == "watcher" else ref(name)
        run = ref(name + "-run")
        claims = assignment.Claims(
            TENANT,
            self.store.project,
            unit,
            group,
            1,
            (assignment.Resource(TARGET, TENANT, self.store.project, unit),),
        )
        launch = assignment.Request(
            self.routes,
            self.store.check_current(self.leadership),
            claims,
            LEAD,
            "lead",
            LEAD_RUN,
            ENV,
            actor,
            unit,
            role,
            "replace" if previous_revision else "launch",
            1,
            RELEASE,
            clock.utc_stamp(0),
            previous_revision,
            previous_revision + 1,
            ref(name + " launch")[:32],
        )
        self.permit(launch)
        if role == "watcher":
            choice = watch.select_watcher(
                (self.subject.question.actor,), (eligible(self.run, fresh=True),)
            )
            reserved = g.reserve_watcher(self.store, launch, choice, verifier=self)
        else:
            reserved = assignment.reserve_assignment(self.store, launch, verifier=self)
        assert reserved.launch and reserved.receipt, reserved
        observed = assignment.Reconciliation(
            reserved.receipt.version, actor, "confirmed", RECORDER
        )
        confirm = replace(
            launch,
            expected_revision=previous_revision + 1,
            sequence=previous_revision + 2,
            event_id=ref(name + " confirm")[:32],
        )
        self.permit(confirm, observed)
        assigned = assignment.reconcile_assignment(
            self.store, confirm, observed, verifier=self
        )
        assert assigned.receipt and assigned.verdict == "allow"
        follow = replace(
            launch,
            operation="follow_up",
            expected_revision=previous_revision + 2,
            sequence=previous_revision + 3,
            event_id=ref(name + " follow")[:32],
        )
        self.permit(follow, slot=assigned.receipt.version)
        direct = replace(self.lead, allowed=(action,), targets=(TARGET,))
        parent = self.grant(name + " original", direct, unit, ROOT)
        body = replace(direct, actor=actor, role=role, parent=parent)
        pin = self.grant(
            name + " actual",
            body,
            unit,
            replace(ROOT, source="delegation", actor=LEAD, role="lead", run=run),
        )
        self.allowed.add((pin, actor, role, action, READ, run))
        result = intake.IntakeResult(
            action,
            "allow",
            (),
            (pin,),
            None,
            {},
            release_id=RELEASE,
            scope=pin,
            lead=LEAD,
        )
        return scope.ScopeRequest(
            result, follow, assigned.receipt.version, run, FLOW, 1, approved=body
        )

    def challenge(
        self,
        req: scope.ScopeRequest,
        *,
        routine: bool = False,
        previous: g.Subject | None = None,
        detail: str = "Two receipts",
        model: str = "a",
        pending: str | None = None,
    ) -> g.Subject:
        risk = p.RiskInput(
            phase="edit",
            action=req.intake.action,
            role="writer",
            mapping="card",
            flows=("routine",) if routine else ("money",),
            signals=(),
            evidence="CONFIRMED" if routine else "UNPROVEN",
            irreversible=False,
        )
        who = req.approved.actor
        actor = watch.Actor(
            pending or ref(who + " premise"),
            "writer",
            watch.Identity(who, ref("a"), ref(model), True),
            ref(who + " context"),
            READ,
        )
        facts = g.Facts("The read is locked", "Two callers overlap", (detail,), ())
        change = g.revision(
            BASE, g.attributed_delta(frozenset((who, ref("writer"))), self.changes)
        )
        pin = req.intake.scope
        assert pin
        binding = p.Binding(
            scope=pin,
            assignment_version=req.assignment_version,
            workflow=FLOW,
            policy_version=1,
            release_id=RELEASE,
            actor=who,
            run=req.run,
            pending=actor.premise,
            revision=change,
            target=READ,
            evidence=facts.digest,
            risk=risk,
        )
        expected = previous.checkpoint if previous else None
        anchors = (
            watch.Anchor("source", "one.py", 2, ref("change")),
            watch.Anchor("checkpoint", "checkpoint.md", 1, facts.digest),
        )
        question = watch.Challenge(
            actor,
            1 if not expected else expected.revision + 1,
            change,
            not routine,
            anchors,
        )
        subject = g.Subject(binding, question, facts, None)
        if routine:
            return subject
        hold = g.hold_for_watch(
            self.store,
            subject,
            g.Action(req, (scope.Destination(risk.action, TARGET, "direct"),)),
            expected=expected,
            verifier=self,
        )
        return replace(subject, checkpoint=hold.version)

    def snapshot(self) -> g.Snapshot:
        self.captures += 1
        return g.Snapshot(self.batch.subjects, BASE, self.changes, self.run, True)

    def consume(
        self, *, source: Activity | None = None, proof: g.Reconciliation | None = None
    ) -> g.Result:
        return g.consume_watch(
            self.store,
            self.batch,
            verifier=self,
            capture=self.snapshot,
            activity=source,
            transport=self.transport,
            reconciliation=proof,
            advisory_action=self.action,
        )


@dataclass
class Sender:
    run: watch.Execution
    answers: tuple[watch.Verdict, ...]
    supports_cap: bool = True
    usage: g.Usage = g.Usage()
    attempts: list[tuple[bytes, str, int | None]] = field(
        default_factory=list[tuple[bytes, str, int | None]]
    )
    timeout: bool = False
    observe: Callable[[], None] | None = None

    def send(self, packet: bytes, *, key: str, output_cap: int | None) -> g.Reply:
        self.attempts.append((packet, key, output_cap))
        if self.observe:
            self.observe()
        if self.timeout:
            raise HarnessError("timeout")
        return g.Reply(self.run, self.answers, self.usage)


def test_consumer_preserves_hold(tmp_path: Path) -> None:
    r = Room(tmp_path)
    result = r.consume()
    assert result.verdict == "allow", result.reason
    assert result.head and result.head.revision == 2 and result.cost.sent == 1
    assert len(r.transport.attempts) == 1
    assert (
        r.subject.checkpoint
        and r.store.check_current(r.subject.checkpoint).status == "held"
    )
    assert result.findings == r.transport.answers
    assert g.rebuild_watch_state(r.store, GROUP).last == "confirmed"
    assert r.consume().reason == "duplicate" and len(r.transport.attempts) == 1


@pytest.mark.parametrize("crash", [False, True])
def test_two_current_followups_only_winner_may_dispatch(
    tmp_path: Path, crash: bool
) -> None:
    r = Room(tmp_path)
    barrier = Barrier(2, timeout=45)

    class Crash(BaseException):
        pass

    def contender() -> str:
        captures = 0

        def snapshot() -> g.Snapshot:
            nonlocal captures
            captures += 1
            if captures == 1:
                barrier.wait()
            elif crash:
                raise Crash
            return r.snapshot()

        try:
            return g.consume_watch(
                r.store,
                r.batch,
                verifier=r,
                capture=snapshot,
                activity=None,
                transport=r.transport,
            ).verdict
        except Crash:
            return "interrupted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(contender) for _ in range(2)]
        results = sorted(f.result(timeout=90) for f in futures)
    assert results == (["hold", "interrupted"] if crash else ["allow", "hold"]), results
    state = g.rebuild_watch_state(r.store, GROUP)
    assert state.last == ("claimed" if crash else "confirmed")
    retry = r.consume()
    assert retry.reason == ("reconcile" if crash else "duplicate")
    assert len(r.transport.attempts) == int(not crash)
    assert (
        r.subject.checkpoint
        and r.store.check_current(r.subject.checkpoint).status == "held"
    )


def test_lost_reply_is_not_permission_to_resend(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.timeout = True
    first = r.consume()
    assert first.reason == "timeout" and first.head and first.cost.sent == 1
    claim = r.store.check_current(first.head)
    assert isinstance(claim.record, d.Observation)
    assert (
        claim.record.subject == "watch"
        and claim.record.outcome == d.ObservationStatus.UNMEASURED
    )
    assert claim.record.gaps == ("unmeasured",) and not claim.record.coverage.observed
    assert claim.record.coverage.result is None
    r.transport.timeout = False
    assert r.consume().reason == "reconcile"
    proof = g.Reconciliation(
        first.head, "confirmed", RECORDER, g.Reply(r.run, r.transport.answers)
    )
    assert r.consume(proof=proof).reason == "reconcile"
    assert len(r.transport.attempts) == 1


def test_advisory_escalates_contradiction(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    assert r.subject.checkpoint is None
    r.transport.answers = (answer(r.subject.question, "REFUTED"),)
    result = r.consume()
    assert result.verdict == "hold" and result.reason == "refuted", result.reason
    state = g.rebuild_watch_state(r.store, GROUP)
    assert state.last == "refuted" and state.follow_up == "lead"
    assert r.store.check_current(state.active[0].checkpoint).status == "held"
    (reply,) = r.transport.answers
    facts = replace(
        r.subject.facts,
        contrary=reply.counterexample,
        observations=(*r.subject.facts.observations, reply.impact),
    )
    risk = replace(
        r.subject.binding.risk, evidence="REFUTED", signals=("contradiction",)
    )
    changed = replace(
        r.subject,
        binding=replace(r.subject.binding, evidence=facts.digest, risk=risk),
        facts=facts,
        checkpoint=state.active[0].checkpoint,
        question=replace(r.subject.question, blocking=True),
    )
    assert changed.binding.evidence != r.subject.binding.evidence
    r.batch = replace(r.batch, advisory=False, subjects=(changed,))
    r.transport.answers = (answer(changed.question),)
    assert r.consume().verdict == "allow"
    assert r.consume().reason == "duplicate" and len(r.transport.attempts) == 2


def test_replay_does_not_upgrade_refutation(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.answers = (answer(r.subject.question, "REFUTED"),)
    assert r.consume().verdict == "hold"
    assert r.consume().verdict == "hold"
    assert len(r.transport.attempts) == 1


def test_checkpoint_cannot_be_used_for_another_question(tmp_path: Path) -> None:
    r = Room(tmp_path)
    q = r.subject.question
    changed = replace(q, actor=replace(q.actor, premise=ref("other")))
    r.batch = replace(r.batch, subjects=(replace(r.subject, question=changed),))
    r.transport.answers = (answer(changed),)
    result = r.consume()
    assert result.verdict == "hold" and not r.transport.attempts


def test_replay_after_unseen_workspace_edit(tmp_path: Path) -> None:
    r = Room(tmp_path)
    assert r.consume().verdict == "allow"
    r.changes = (replace(r.changes[0], after=b"edited"),)
    assert r.consume().verdict == "hold"
    assert len(r.transport.attempts) == 1


def permit_proof(r: Room, proof: g.Reconciliation) -> None:
    state = g.rebuild_watch_state(r.store, r.batch.group)
    target = g.reconciliation_target(proof, r.batch, state.slot)
    r.allowed.add(
        (r.leadership, RECORDER.actor, "recorder", "verify", target, RECORDER.run)
    )


def test_confirmed_and_absent_reconciliation(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.timeout = True
    first = r.consume()
    assert first.head and first.reason == "timeout"
    unfenced = g.Reconciliation(first.head, "absent", RECORDER, None)
    permit_proof(r, unfenced)
    assert r.consume(proof=unfenced).reason == "reconcile"
    assert len(r.transport.attempts) == 1
    absent = replace(unfenced, fence_proof=ref("sender fenced and no delivery"))
    permit_proof(r, absent)
    assert (
        r.consume(proof=replace(absent, fence_proof=ref("wrong proof"))).reason
        == "reconcile"
    )
    second = r.consume(proof=absent)
    assert second.head and second.reason == "timeout" and second.head != first.head
    assert len({key for _, key, _ in r.transport.attempts}) == 2
    assert r.consume(proof=absent).reason == "reconcile"
    confirmed = g.Reconciliation(
        second.head, "confirmed", RECORDER, g.Reply(r.run, r.transport.answers)
    )
    permit_proof(r, confirmed)
    forged = replace(
        confirmed, response=g.Reply(r.run, (answer(r.subject.question, "REFUTED"),))
    )
    assert r.consume(proof=forged).reason == "reconcile"
    accepted = r.consume(proof=confirmed)
    assert accepted.verdict == "allow" and accepted.cost.sent == 0, accepted.reason
    assert len(r.transport.attempts) == 2


def release(
    r: Room,
    actor: str,
    role: d.Role,
    *,
    proof: d.VersionRef | None = None,
    new: bool = True,
    covered: bool = True,
) -> tuple[d.Receipt, p.PremiseResult]:
    held = r.subject.checkpoint
    assert held
    previous = r.store.check_current(held).record
    assert isinstance(previous, d.PremiseCheckpoint)
    b = r.subject.binding
    observed = ref("new measurement") if new else b.evidence
    binding = replace(
        b,
        risk=replace(b.risk, evidence="CONFIRMED"),
        revision=ref("after repair"),
        evidence=observed,
    )
    source = replace(RECORDER, run=b.run)
    if not proof:
        record = d.Observation(
            b.scope,
            "evidence",
            RELEASE,
            ENV,
            "local",
            "private",
            "writer",
            clock.utc_stamp(0),
            d.ObservationStatus.OK,
            d.Coverage(1, 1, previous.expected, observed),
            (),
        )
        event = d.Event(
            d.RecordRef(b.scope.ref.key, "observation", ref("proof")),
            ref("proof")[:32],
            1,
            source,
            record,
        )
        proof = r.store.append(event, expected_revision=0).version
    body = replace(
        previous, actual=observed, verdict="CONFIRMED", action_taken="proceed"
    )
    change = d.Event(
        p.checkpoint_ref(binding), ref("release")[:32], held.revision + 1, source, body
    )
    approval = p.Approval(
        actor=actor,
        role=role,
        run=LEAD_RUN,
        held=held,
        proof=proof,
        event_id=change.event_id,
        proceed_digest=p.checkpoint_digest(body),
        runtime=ENV,
        venue="local",
        mode="private",
    )
    target = p.approval_target(r.writer, r.action.destinations, binding, approval)
    r.allowed.add((r.leadership, actor, role, "approve_unit", target, LEAD_RUN))
    receipt = p.release_hold(
        r.store,
        r.writer,
        r.action.destinations,
        binding,
        change,
        approval=approval,
        verifier=r,
    )
    result = p.check_current_premise(
        r.store,
        r.writer,
        r.action.destinations,
        binding,
        approval=approval,
        version=receipt.version,
        verifier=r,
        covered=covered,
        release_receipt=receipt,
    )
    return receipt, result


def test_watch_is_never_proof(tmp_path: Path) -> None:
    r = Room(tmp_path)
    result = r.consume()
    assert result.head and result.head.revision == 2
    record = r.store.check_current(result.head).record
    assert isinstance(record, d.Observation) and record.subject == "watch"
    assert record.outcome == d.ObservationStatus.OK and record.coverage.result
    assert record.coverage.observed == record.coverage.expected == 1 and not record.gaps
    with pytest.raises(HarnessError):
        release(r, LEAD, "lead", proof=result.head)
    receipt, effect = release(r, LEAD, "lead")
    assert receipt.version.revision == 2 and effect.verdict == "allow", effect.reason


def test_fresh_evidence_only_once(tmp_path: Path) -> None:
    r = Room(tmp_path)
    assert r.consume().verdict == "allow"
    for idx, reason in enumerate((None, "replan")):
        r.subject = r.challenge(r.writer, previous=r.subject, detail=f"new {idx}")
        r.batch = replace(r.batch, subjects=(r.subject,))
        r.transport.answers = (answer(r.subject.question),)
        assert r.consume().reason == reason
    assert len(r.transport.attempts) == 2


# Matrix observers count only the operation requested in this step. A valid
# challenge, a handoff and a cleared edit are three different operations.
type Step = dict[str, Any]


@dataclass
class Observed:
    reason: str | None = None
    gap: bool = False
    tier: str = "existing"
    actor: str = "watcher"
    generation: int = 1
    turns: int = 0
    transferred: int | None = None
    late: bool = False
    steps: tuple[matrix.Verdict, ...] = ()
    operations: list[str] = field(default_factory=list[str])

    def accept(self, name: str) -> None:
        if not self.reason and not self.gap:
            self.operations.append(name)

    def outcome(self, key: str) -> matrix.Outcome:
        verdict: matrix.Verdict = (
            "hold" if self.reason else "report" if self.gap else "allow"
        )
        effects = (
            "actor_" + self.actor,
            "tier_" + self.tier,
            "hold_lead" if self.reason else "no_new_hold",
            "order_after_effect" if self.late else "order_before_effect",
        )
        counts = {
            "watches": self.turns,
            "effects": len(self.operations),
            "generation": self.generation,
        }
        if self.tier == "same_model":
            effects += ("no_independence",)
        if self.transferred is not None:
            counts["bytes"] = self.transferred
        return matrix.Outcome(
            key,
            verdict,
            reason=self.reason,
            counts=tuple(counts.items()),
            effects=effects,
            steps=self.steps,
        )


def named(number: int) -> str:
    return "writer" if number == 1 else str(number)


def mapped(number: int) -> str:
    return "a" if number == 1 else str(number)


def identity(values: list[int]) -> watch.Identity:
    actor, provider, model = values
    return watch.Identity(
        ref(named(actor)), ref(mapped(provider)), ref(mapped(model)), True
    )


def actor_for(values: list[int]) -> watch.Actor:
    person = identity(values)
    return watch.Actor(
        ref(person.actor + " premise"),
        "writer",
        person,
        ref(person.actor + " context"),
        READ,
    )


def route_for(values: list[int]) -> watch.Execution:
    return replace(execution(named(values[0])), identity=identity(values))


def select_case(project: str, home: Path, x: Step) -> Observed:
    actors = (actor_for(x["actor"]),)
    choices: list[watch.Candidate] = []
    for values in x["candidates"]:
        key = values[0]
        run = route_for(values)
        candidate = replace(
            run,
            isolated=key in x["isolated"],
            identity=replace(run.identity, verified=key in x["verified"]),
        )
        choices.append(
            replace(eligible(candidate, fresh=True), available=key in x["available"])
        )
    plan = watch.select_watcher(actors, tuple(choices))
    run = plan.chosen
    if not run:
        reasons = {e.reason for e in plan.excluded}
        return Observed(
            "alias-as-provider"
            if "isolation" in reasons
            else "unverified-model"
            if "unverified-model" in reasons
            else plan.reason
        )
    if not x["executed"] or identity(x["executed"]) != run.identity:
        return Observed("unverified-model")
    room = Room(home, project, run=run)
    assert room.subject.question.actor == actors[0]
    room.batch = replace(
        room.batch,
        candidates=tuple(replace(c, fresh=c.execution != run) for c in choices),
    )
    watched = room.consume()
    assert watched.selection and watched.selection.chosen == run
    result = Observed(
        watched.reason, turns=len(room.transport.attempts), generation=run.generation
    )
    result.tier = {
        "cross-provider": "cross_provider",
        "same model, not independent": "same_model",
        "cross-model within provider": "cross_model",
    }[watched.selection.tiers[0].label]
    if watched.verdict == "allow":
        result.accept("select")
    return result


def answer_case(x: Step) -> Observed:
    op = x["op"]
    actor = actor_for([x.get("current_actor", 1), 1, 1])
    run = execution()
    q = watch.Challenge(
        actor,
        1,
        ref(str(x.get("revision", 1))),
        True,
        (
            watch.Anchor(
                "receipt", "receipt.md", 2, ref(json.dumps(x, sort_keys=True))
            ),
            watch.Anchor("checkpoint", "checkpoint.md", 2, ref("checkpoint")),
        ),
    )
    if op == "answer":
        reply = answer(q, x["evidence"])
        reply = replace(
            reply,
            premise=actor_for([x["actor"], 1, 1]).premise,
            revision=ref(str(x["reply_revision"])),
            anchor=replace(reply.anchor, line=x["line"]),
        )
        reason = reply.status.lower()
    else:
        if op == "entry":
            ok = x["declared_at"] == x["installed_from"] or (
                x["declared_at"] == "root" and x["root_packaged"]
            )
            reason = "root-script"
        elif op == "header":
            ok = x["origin"] == "publisher" and x["content"] == x["published_content"]
            reason = "copied-header"
        else:
            assert op == "measure"
            ok = all(
                boundary in x["budgets"] and n <= x["budgets"][boundary]
                for boundary, n in zip(x["boundaries"], x["samples"], strict=True)
            )
            reason = "wrong-budget"
        reply = answer(q, "CONFIRMED" if ok else "REFUTED")
    checked = watch.validate_verdicts((q,), (reply,), selected=run, executed=run)
    if not checked.complete:
        return Observed(
            "actor-change" if checked.reason == "inventory" else checked.reason
        )
    out = Observed(None if checked.answers[0].status == "CONFIRMED" else reason)
    out.accept(op)
    return out


def activity_case(project: str, x: Step) -> Observed:
    bounds = Window(
        ref("writer"),
        ENV,
        ref("writer-run"),
        x["after"],
        x["decision"],
        TENANT,
        ref(project),
        GROUP,
    )
    source = Activity({}, x["consuming"])
    after = bounds.after
    for span in x["pages"]:
        if span is None:
            source.pages[after] = None
            break
        first, last = span
        page = replace(bounds, after=after, through=x["through"])
        items = tuple(
            Item(
                i,
                ref(str(i)),
                1,
                ref("source"),
                True,
                True,
                True,
                True,
                False,
                True,
                "progress",
                "fact",
            )
            for i in [*x["late"], *range(first, last + 1)]
        )
        source.pages[after] = Page(page, items, last, last < page.through, len(items))
        after = last
    result = g.read_activity(source, bounds, g.WatchBudget())
    if source.consuming:
        assert not source.reads
    if "window" in result.gaps and x["decisive"]:
        return Observed("wrong-window")
    return Observed(gap=bool(result.gaps))


def slot_case(r: Room, x: Step) -> Observed:
    req = r.watcher.assignment
    matching = x["group"] == x["requested_group"]
    claims = replace(
        req.claims, group=GROUP if matching else ref(str(x["requested_group"]))
    )
    actor = (
        req.destination
        if x["destination"] == x["active"]
        else ref(str(x["destination"]))
    )
    req = replace(req, claims=claims, destination=actor, operation=x["operation"])
    if req.operation == "launch":
        r.permit(req)
        choice = watch.select_watcher(
            (r.subject.question.actor,),
            (eligible(execution(str(x["destination"])), fresh=True),),
        )
        result = g.reserve_watcher(r.store, req, choice, verifier=r)
        failure = "duplicate-watcher"
    else:
        result = assignment.check_current_assignment(
            r.store, req, r.watcher.assignment_version, verifier=r
        )
        failure = "wrong-group"
    out = Observed(
        None if result.verdict == "allow" else failure, turns=int(result.launch)
    )
    out.accept(req.operation)
    return out


def release_case(r: Room, steps: list[Step]) -> Observed:
    x = next(s for s in steps if s["op"] == "release")
    assert x["subject"] == "writer" and x["lead"] == "lead"
    held = r.subject.checkpoint
    assert held and r.store.check_current(held).status == "held"
    last = steps[-1]
    try:
        receipt, effect = release(
            r,
            ref(x["actor"]),
            x["role"],
            new=x["new_proof"],
            covered=last.get("covered", True),
        )
    except HarnessError as exc:
        assert exc.code == "premise_approval", exc.code
        return Observed(
            "writer-self-clear" if x["subject"] == x["actor"] else "watcher-approves"
        )
    assert (
        last["op"] == "effect"
        and last["proof_current"]
        and last["action"] == r.subject.binding.risk.action
    )
    out = Observed(
        effect.reason,
        actor=x["role"],
        generation=receipt.version.revision,
        steps=("hold", "allow", effect.verdict),
    )
    if effect.verdict == "allow":
        out.accept(last["action"])
    return out


def store_case(room: Room, steps: list[Step]) -> Observed:
    x = steps[0]
    op = x["op"]
    if op == "slot":
        return slot_case(room, x)
    if op in ("release", "checkpoint"):
        return release_case(room, steps)
    if op == "batch":
        first, second = x["actors"]
        assert first == [1, 1, 1] and x["scopes"][0] == x["scopes"][1]
        other = room.setup(named(second[0]), "writer", "edit")
        subject = room.challenge(
            other, model=mapped(second[2]), detail=str(x["revisions"][1])
        )
        room.batch = replace(room.batch, subjects=(room.subject, subject))
        room.transport.answers = tuple(answer(s.question) for s in room.batch.subjects)
        watched = room.consume()
        out = Observed(watched.reason, turns=len(room.transport.attempts))
        if watched.verdict == "allow" and len(watched.findings) == len(x["actors"]):
            out.accept(op)
        return out
    if op == "project":
        requested = x["requested"]
        permitted = set(x["approved"]) - set(x["excluded"])
        if not set(requested) <= permitted:
            room.batch = replace(
                room.batch,
                destinations=tuple(
                    scope.Destination(
                        "watch", TARGET if k in permitted else ref(str(k)), "direct"
                    )
                    for k in requested
                ),
            )
        room.changes = tuple(
            g.FileChange(
                f"{k}.py", None if owner is None else ref(named(owner)), b"old", b"new"
            )
            for k, owner in zip(requested, x["owners"], strict=True)
        )
        result = room.consume()
        count = len(room.transport.attempts)
        if result.reason == "access":
            return Observed(
                "access-widen",
                turns=count,
                transferred=sum(
                    len(packet) for packet, _, _ in room.transport.attempts
                ),
            )
        return Observed(
            "unattributed-diff" if result.reason == "unattributed" else result.reason,
            turns=count,
        )
    if op == "receive":
        prior = x["previous"]
        assert x["delivery"] > prior["delivery"] and x["pending"] == prior["pending"]
        assert room.consume().verdict == "allow"
        old = room.subject.checkpoint
        assert old
        if prior["evidence"] != x["evidence"] or prior["revision"] != x["revision"]:
            new = room.challenge(
                room.writer, previous=room.subject, detail=str(x["evidence"])
            )
            assert (
                new.checkpoint
                and room.store.check_current(new.checkpoint).status == "held"
            )
            out = Observed(generation=new.checkpoint.revision)
            if room.store.check_current(old).status != "held":
                out.accept("replace")
            return out
        duplicate = room.consume()
        assert duplicate.reason == "duplicate"
        return Observed(turns=duplicate.cost.sent)
    if op in ("answer", "accept"):
        # Both rows start at the result boundary of an existing watch.
        # Count only *new* sends there, and separately prove the original send.
        order = False
        if op == "answer":
            room.transport.timeout = x["elapsed"] >= x["deadline"]
            if x["evidence"] is None:
                room.transport.answers = ()
        else:
            order = (
                x["effect_position"]
                < x["contradiction_position"]
                < x["acceptance_position"]
            )
            room.batch = replace(room.batch, after_effect=order)
            room.transport.answers = (answer(room.subject.question, "REFUTED"),)
        observed = room.consume()
        original = len(room.transport.attempts)
        assert observed.cost.sent == original == 1
        duplicate = room.consume()
        assert duplicate.verdict == "hold" and duplicate.cost.sent == 0
        result = Observed(turns=len(room.transport.attempts) - original, late=order)
        if op == "answer":
            assert duplicate.reason == "reconcile"
            result.reason = observed.reason
        else:
            state = g.rebuild_watch_state(room.store, GROUP)
            assert room.subject.checkpoint is None and observed.findings
            held = room.store.check_current(state.active[0].checkpoint)
            if (
                observed.inspect_effect
                and observed.reason == "refuted"
                and held.status == "held"
            ):
                result.reason = "late-revocation"
        result.accept(op)
        return result
    assert op == "resume"
    view = g.watch_directory(room.store, room.batch.group) / "WATCH_STATE.md"
    if x["authority_generation"] is not None:
        assert room.consume().verdict == "allow"
        view.unlink()
    if x["projection"]:
        view.write_text("# Unverified projection\n")
    try:
        state = g.rebuild_watch_state(room.store, GROUP)
    except HarnessError as exc:
        assert exc.code == "watch_missing"
        return Observed(gap=True)
    assert (
        state.selection.chosen
        and state.selection.chosen.generation == x["receipt_generation"]
    )
    out = Observed(generation=state.selection.chosen.generation)
    if view.is_file() and state.group == room.batch.group:
        out.accept(op)
    return out


def evaluate(project: str, steps: list[Step]) -> Observed:
    x = steps[0]
    op = x["op"]
    if op == "activity":
        return activity_case(project, x)
    if op == "packet":
        cost = g.Cost(input_estimate=g.measure("x" * (4 * x["metered_input"])))
        budget = g.WatchBudget(packet=x["input_budget"])
        return Observed(gap="input" in cost.overruns(budget))
    if op == "handoff":
        actor = replace(actor_for(x["actor"]), context=ref(str(x["contexts"][0])))

        def candidate(index: int, key: str) -> watch.Execution:
            run = route_for(x[key])
            return replace(
                run,
                context=ref(str(x["contexts"][index])),
                identity=replace(run.identity, verified=x[key][0] in x["verified"]),
            )

        result = Observed()
        if watch.distinct_reviewer(
            (actor,), candidate(1, "watcher"), candidate(2, "reviewer")
        ):
            result.accept(op)
        else:
            result.reason = "reviewer"
        return result
    timeout = op == "answer" and (
        x["elapsed"] >= x["deadline"] or x.get("evidence") is None
    )
    if op in ("answer", "entry", "header", "measure") and not timeout:
        return answer_case(x)
    if op == "checkpoint":
        risk = p.RiskInput(
            phase=x["phase"],
            action=x["action"],
            role=x["role"],
            mapping="card",
            flows=tuple(x["flows"]),
            signals=tuple(x["signals"]),
            evidence=x["evidence"],
            irreversible=False,
        )
        required = p.classify_risk(risk).watch
        if len(steps) == 1:
            return Observed(
                "missed-critical"
                if required and risk.phase not in x["checked"]
                else None
            )
        assert required
    with TemporaryDirectory() as home:
        if op == "cancel":
            room = Room(Path(home), project)
            revisions: list[int] = []
            room.transport.observe = lambda: revisions.append(terminate_watcher(room))
            claim = room.consume()
            room.transport.observe = None
            assert claim.verdict == "hold" and claim.reason == "old-lead"
            assert claim.head and not claim.findings and len(revisions) == 1
            sent = len(room.transport.attempts)
            assert sent == 1
            result = Observed("cancelled-watch", generation=room.run.generation)
            if x["replace"]:
                close_failed(room, abort_proof(claim.head, "slot_revoked"))
                replace_watcher(room, revisions[0])
                _, effect = release(room, LEAD, "lead")
                assert effect.verdict == "allow"
                result = Observed(generation=room.run.generation)
                result.accept(room.subject.binding.risk.action)
            result.turns = len(room.transport.attempts) - sent
            return result
        if op == "select":
            return select_case(project, Path(home), x)
        return store_case(
            Room(
                Path(home),
                project,
                run=route_for(x["watcher"]) if op == "batch" else None,
                routine=op == "accept",
            ),
            steps,
        )


def check_watches(batch: tuple[matrix.CaseInput, ...]) -> tuple[matrix.Outcome, ...]:
    return tuple(
        evaluate(item.payload["project"], item.payload["steps"]).outcome(item.id)
        for item in batch
    )


def test_watch_matrix() -> None:
    observed: set[tuple[str | None, int, bool]] = set()
    consume = g.consume_watch

    def trace(*args: Any, **kwargs: Any) -> g.Result:
        result = consume(*args, **kwargs)
        observed.add((result.reason, result.cost.sent, result.inspect_effect))
        return result

    with patch.object(g, "consume_watch", side_effect=trace):
        report = matrix.run_matrix({17: check_watches})
    assert {("timeout", 1, False), ("refuted", 1, True)} <= observed
    assert not report.failed and not report.issues, (report.failed, report.issues)
    assert len(report.executed) == 42
    assert not {key for key, number in report.pending if number == 17}
    assert {key for key, number in report.executed if number == 17} >= {
        "17.r.cancelled-watch",
        "17.g.reconciled-watch",
    }
    print("watch inventory", len(report.executed), "executed and matched")


def test_checker_uses_changed_fact_under_same_id() -> None:
    items = tuple(
        matrix.CaseInput(
            "trial",
            17,
            {
                "project": "acme",
                "steps": [
                    {
                        "op": "header",
                        "origin": source,
                        "content": 1,
                        "published_content": 1,
                    }
                ],
            },
        )
        for source in ("author", "publisher")
    )
    bad, good = check_watches(items)
    assert bad.reason == "copied-header" and good.verdict == "allow"
    assert dict(bad.counts)["effects"] == 0 and dict(good.counts)["effects"] == 1


def test_attribution_and_cost() -> None:
    before, after = snapshots()
    old = {e.path: e.content for e in before}
    current = {e.path for e in after}
    changes = tuple(
        g.FileChange(
            e.path,
            e.owner,
            old.get(e.path),
            e.content if e.path in current else None,
            e.tracked,
            e.generated,
        )
        for e in (*after, before[1])
    )
    owned = frozenset((ref("writer"),))
    for size in (1, 1000):
        noise = tuple(replace(changes[1], path=f"near/{i}.py") for i in range(size))
        with patch.object(hashlib, "sha256", wraps=hashlib.sha256) as counted:
            items = g.attributed_delta(owned, changes + noise)
        assert counted.call_count == 5
        assert {item.path for item in items} == {
            "one.py",
            "two.py",
            "four.py",
            "five.py",
        }
        print("unrelated", size, "owned input hashes", counted.call_count)
    with pytest.raises(HarnessError):
        g.attributed_delta(owned, (replace(changes[0], owner=None),))
    with pytest.raises(HarnessError):
        g.attributed_delta(owned, changes + changes)


def test_faulty_pages_keep_contiguous_acknowledgement() -> None:
    window, source = feed(21)
    first = source.pages[window.after]
    assert first
    for page in (
        None,
        replace(first, next_position=window.after),
        replace(first, has_more=False),
        replace(first, items=first.items * 2),
        replace(first, window=replace(window, run=ref("other"))),
        replace(first, window=replace(window, environment=ref("other"))),
    ):
        trial = Activity({window.after: page})
        seen = g.read_activity(trial, window, g.WatchBudget())
        assert (
            seen.gaps
            and seen.cursor
            and seen.cursor.position == window.after
            and seen.continuation == window
        )
        assert len(trial.reads) == 1 and not seen.facts
    source.pages[first.next_position] = None
    result = g.read_activity(source, window, g.WatchBudget())
    assert (
        "missing" in result.gaps
        and result.cursor
        and result.cursor.position == first.next_position
    )
    assert result.continuation == replace(window, after=first.next_position)
    assert g.read_activity(
        source, window, g.WatchBudget(), prior=result.cursor
    ).gaps == {"cursor"}
    assert len(source.reads) == 2


def test_filter_before_exposure_and_resolve_late_completion() -> None:
    window, source = feed(9)
    page = source.pages[window.after]
    assert page
    i = page.items
    items = (
        replace(i[0], permitted=False),
        replace(i[1], local=False),
        replace(i[2], synthetic=True),
        replace(i[3], visible=False),
        replace(i[4], kind="other"),
        replace(i[5], relevant=False),
        replace(i[6], completed=False),
        i[7],
        i[7],
    )
    source.pages[window.after] = replace(page, items=items)
    seen = g.read_activity(source, window, g.WatchBudget())
    assert seen.facts == ((i[7].source, i[7].summary),)
    assert (
        seen.gaps == {"pending"}
        and seen.cursor
        and seen.cursor.unresolved == (i[6].position,)
    )
    next_window = replace(window, after=window.through, through=window.through + 1)
    source.pages[next_window.after] = Page(
        next_window, (replace(i[6], revision=2),), next_window.through, False, 1
    )
    done = g.read_activity(source, next_window, g.WatchBudget(), prior=seen.cursor)
    assert not done.gaps and done.facts == ((i[6].source, i[6].summary),)
    assert done.cursor and not done.cursor.unresolved


def test_invalid_or_unavailable_packets_fail_closed(tmp_path: Path) -> None:
    r = Room(tmp_path)
    bounds, source = feed(1)
    page = source.pages[bounds.after]
    assert page
    r.batch = replace(r.batch, windows=(bounds,))
    for text in ("private" + "fixture", "\ud800"):
        source.pages[bounds.after] = replace(
            page, items=(replace(page.items[0], summary=text),)
        )
        result = r.consume(source=source)
        assert result.verdict == "hold" and not result.cost.sent
    source.pages[bounds.after] = page
    with patch.object(g, "measure", side_effect=ValueError):
        assert r.consume(source=source).verdict == "hold"
    with patch.object(leak, "scan_fields", side_effect=ValueError):
        assert r.consume(source=source).verdict == "hold"
    for snapshot in (
        None,
        replace(r.snapshot(), complete=False),
        replace(r.snapshot(), execution=execution("other")),
        replace(r.snapshot(), initial=True),
    ):
        with patch.object(r, "snapshot", return_value=snapshot):
            assert r.consume(source=source).verdict == "hold"
    assert not r.transport.attempts


def test_at_cap_packet_and_unlocked_handoff(tmp_path: Path) -> None:
    r = Room(tmp_path)
    bounds, source = feed(1)
    page = source.pages[bounds.after]
    assert page
    r.batch = replace(r.batch, windows=(bounds,), decisive_activity=True)
    observed: list[str] = []

    def inspect() -> None:
        assert_unlocked(r.store.root / "lock")
        # A separate writer must be able to acquire the SQL transaction too.
        with database.connection(r.store.root / "history", write=True) as db:
            db.execute("PRAGMA busy_timeout=0")
            db.execute("BEGIN IMMEDIATE")
            db.execute("ROLLBACK")
        assert_unlocked(g.watch_directory(r.store, GROUP) / "projection.lock")
        assert (
            r.subject.checkpoint
            and r.store.check_current(r.subject.checkpoint).status == "held"
        )
        observed.append("outside")

    r.transport.observe = inspect
    source.observer = inspect
    # Calibrate with the actual serialized packet including framing.
    r.batch = replace(r.batch, budget=g.WatchBudget(packet=1))
    over = r.consume(source=source)
    assert (
        over.reason == "targeted-read"
        and len(over.gaps) == 2
        and not r.transport.attempts
    )
    budget = g.WatchBudget()
    r.batch = replace(r.batch, budget=budget)

    def padded(units: int) -> Page:
        return replace(
            page,
            items=(
                replace(page.items[0], summary=page.items[0].summary + "x" * units),
            ),
        )

    extra = (budget.packet - over.cost.input_estimate) * 4
    source.pages[bounds.after] = padded(extra + 4)
    over = r.consume(source=source)
    assert over.cost.input_estimate == 4097 and over.verdict == "hold"
    assert "packet" in over.gaps and not r.transport.attempts
    source.pages[bounds.after] = padded(extra)
    result = r.consume(source=source)
    assert result.verdict == "allow" and result.cost.input_estimate == 4096, (
        result.reason
    )
    assert result.cost.warnings(budget) == ("input",)
    assert len(observed) == 4 and r.transport.attempts[0][2] == 768
    assert result.cost.usage == g.Usage() and result.cost.wire_bytes == len(
        r.transport.attempts[0][0]
    )
    assert result.cost.tool_bytes == 1 and result.cost.pages == 1
    assert g.measure("🧭" * 8192) == 4096 and g.measure("🧭" * 8192 + "x") == 4097


def test_unmetered_route_and_metered_overrun(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.supports_cap = False
    r.transport.usage = g.Usage(cached=101, uncached=99, output=769, retries=0)
    result = r.consume()
    assert result.verdict == "report" and result.gaps == ("overrun",)
    assert r.transport.attempts[0][2] is None
    state = g.rebuild_watch_state(r.store, GROUP)
    assert state.cost.usage == r.transport.usage and state.warnings == ("reply",)
    assert state.gaps == result.gaps
    assert r.consume().verdict == "report"


def test_changed_during_transport_and_stale_assignment(tmp_path: Path) -> None:
    r = Room(tmp_path)

    def revoke() -> None:
        pin = r.watcher.assignment_version
        r.store.invalidate(
            pin.ref,
            "stale_observation",
            expected_revision=pin.revision,
            event_id=ref("revoke")[:32],
            sequence=pin.revision + 1,
            provenance=ROOT,
        )

    r.transport.observe = revoke
    result = r.consume()
    assert (
        result.verdict == "hold"
        and not result.findings
        and len(r.transport.attempts) == 1
    )
    assert g.rebuild_watch_state(r.store, GROUP).last == "claimed"
    assert r.consume().verdict == "hold" and len(r.transport.attempts) == 1


def test_late_row_cannot_replace_an_unrelated_pending_observation() -> None:
    window, source = feed(1)
    first = source.pages[window.after]
    assert first
    source.pages[window.after] = replace(
        first, items=(replace(first.items[0], completed=False),)
    )
    prior = g.read_activity(source, window, g.WatchBudget())
    next_window = replace(window, after=window.through, through=window.through + 1)
    incoming = replace(first.items[0], identity=ref("other"), revision=2)
    source.pages[next_window.after] = Page(
        next_window, (incoming,), next_window.through, False, 1
    )
    seen = g.read_activity(source, next_window, g.WatchBudget(), prior=prior.cursor)
    assert (
        seen.gaps
        and not seen.facts
        and prior.cursor
        and seen.cursor
        and seen.cursor.unresolved == prior.cursor.unresolved
    )


def test_out_of_order_activity_is_a_gap() -> None:
    window, source = feed(2)
    first = source.pages[window.after]
    assert first
    source.pages[window.after] = replace(first, items=first.items[::-1])
    result = g.read_activity(source, window, g.WatchBudget())
    assert result.gaps and result.cursor and result.cursor.position == window.after


def test_preplan_baseline_is_explicit(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    r.changes = ()
    s = r.challenge(r.writer, routine=True)
    risk = replace(s.binding.risk, phase="plan")
    subject = replace(s, binding=replace(s.binding, risk=risk))
    r.batch = replace(r.batch, subjects=(subject,))
    r.transport.answers = (answer(subject.question),)
    result = r.consume()
    assert result.verdict == "hold" and not r.transport.attempts

    ready = replace(r.snapshot(), initial=True)
    with patch.object(r, "snapshot", return_value=ready):
        assert r.consume().verdict == "allow"


def test_stale_assignment_and_verifier_fail_closed(tmp_path: Path) -> None:
    r = Room(tmp_path)
    for verifier in (None, r):
        with patch.object(r, "verify", side_effect=RuntimeError):
            denial = g.consume_watch(
                r.store,
                r.batch,
                verifier=verifier,
                capture=r.snapshot,
                activity=None,
                transport=r.transport,
            )
        assert denial.verdict == "hold" and denial.cost.sent == 0
    grants = r.allowed.copy()
    r.allowed.clear()
    assert r.consume().verdict == "hold"
    r.allowed = grants
    assert not r.captures
    bounds, source = feed(1)
    source.observer = lambda: r.timer.advance(86401)
    r.batch = replace(r.batch, windows=(bounds,))
    assert r.consume(source=source).verdict == "hold"
    assert source.reads and not r.transport.attempts


def test_missing_or_changed_receipt_cannot_be_replaced_by_markdown(
    tmp_path: Path,
) -> None:
    r = Room(tmp_path)
    result = r.consume()
    assert result.head
    origin = r.store.check_current(result.head).provenance
    assert origin
    folder = g.watch_directory(r.store, GROUP)
    view = folder / "WATCH_STATE.md"
    content = view.read_bytes()
    assert b"Two callers" not in content and b"one.py" not in content
    view.write_bytes(b"old")
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(g.rebuild_watch_state, r.store, GROUP) for _ in range(2)]
        assert all(t.result(timeout=45).last == "confirmed" for t in tasks)
    assert view.read_bytes() == content
    raw = folder / origin.source_digest
    raw.unlink()
    assert r.consume().verdict == "hold"
    raw.write_bytes(b"{}")
    assert r.consume().verdict == "hold"
    assert len(r.transport.attempts) == 1


def test_failure_after_view_publication_does_not_authorize_replacement(
    tmp_path: Path,
) -> None:
    r = Room(tmp_path)
    write = files.atomic_write

    def uncertain(path: Path, data: bytes, **kwargs: Any) -> bool:
        result = write(path, data, **kwargs)
        if Path(path).name == "WATCH_STATE.md":
            raise OSError
        return result

    with patch.object(files, "atomic_write", side_effect=uncertain):
        denied = r.consume()
    assert denied.verdict == "hold" and denied.head
    assert r.store.check_current(denied.head).status == "current"
    assert g.rebuild_watch_state(r.store, GROUP).last == "claimed"
    assert r.consume().reason == "reconcile" and not r.transport.attempts
    close_failed(r, abort_proof(denied.head, "pre_send_abort"))
    assert not r.transport.attempts


def test_invalid_execution_cannot_record_a_result(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.run = replace(
        r.run, identity=replace(r.run.identity, model=ref("changed"))
    )
    result = r.consume()
    assert result.verdict == "hold" and result.reason == "execution-changed"
    assert g.rebuild_watch_state(r.store, GROUP).last == "claimed"
    assert r.consume().reason == "reconcile" and len(r.transport.attempts) == 1


def test_activity_exhaustion_and_unknown_optional_data(tmp_path: Path) -> None:
    r = Room(tmp_path)
    bounds, source = feed(321)
    r.batch = replace(r.batch, windows=(bounds,))
    result = r.consume(source=source)
    assert result.verdict == "hold" and result.gaps == ("ceiling",)
    assert (
        result.cost.capped == 1
        and result.cost.pages == 16
        and "pages" in result.cost.warnings(r.batch.budget)
    )
    assert result.continuations == (replace(bounds, after=bounds.through - 2),)
    assert not r.transport.attempts
    r.batch = replace(r.batch, decisive_activity=True)
    assert r.consume().verdict == "hold" and not r.transport.attempts
    r.batch = replace(r.batch, decisive_activity=False)
    optional = r.consume()
    assert optional.verdict == "report" and optional.gaps == ("unavailable",)
    assert len(r.transport.attempts) == 1


def test_final_context_is_disjoint() -> None:
    actor = actor_for([1, 1, 1])
    run = execution()
    candidate = execution("other")
    assert watch.distinct_reviewer((actor,), run, candidate)
    for conflict in (
        run,
        replace(candidate, context=run.context),
        replace(candidate, identity=actor.identity),
        replace(candidate, identity=replace(candidate.identity, verified=False)),
    ):
        assert not watch.distinct_reviewer((actor,), run, conflict)


def test_routine_and_recursive_do_not_contact_reader(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    bounds, source = feed(1)
    r.batch = replace(r.batch, windows=(bounds,), advisory=False)
    assert r.consume(source=source).reason == "routine"
    b = r.subject.binding
    risk = replace(b.risk, role="watcher", flows=("money",))
    r.batch = replace(
        r.batch, subjects=(replace(r.subject, binding=replace(b, risk=risk)),)
    )
    assert r.consume(source=source).reason == "recursive"
    assert not source.reads and not r.transport.attempts and r.captures == 0


@pytest.mark.parametrize(
    ("role", "foreign_group"), [("lead", False), ("reviewer", False), ("lead", True)]
)
def test_other_examined_roles_use_their_own_binding(
    tmp_path: Path, role: Literal["lead", "reviewer"], foreign_group: bool
) -> None:
    r = Room(tmp_path)
    request: p.Request
    action: d.Action
    if role == "lead":
        action = "plan"
        body = replace(r.lead, allowed=(action,), targets=(TARGET,))
        pin = r.grant("plan", body, r.writer.assignment.unit, ROOT)
        result = intake.IntakeResult(
            "plan",
            "allow",
            (),
            (pin,),
            None,
            {},
            release_id=RELEASE,
            scope=pin,
            lead=LEAD,
        )
        request = scope.LeadScopeRequest(
            result,
            r.routes,
            r.writer.assignment.claims,
            ENV,
            LEAD,
            LEAD_RUN,
            FLOW,
            1,
            RELEASE,
            approved=body,
        )
        target = assignment.leadership_target(
            r.routes, request.claims, environment=ENV, release_id=RELEASE
        )
        assert isinstance(target, str)
        r.allowed.add((r.leadership, LEAD, role, "verify", target, LEAD_RUN))
        r.allowed.add((pin, LEAD, role, action, READ, LEAD_RUN))
        slot = r.leadership
    else:
        action = "review"
        request = r.setup("reviewer", role, action)
        pin = request.intake.scope
        assert pin
        slot = request.assignment_version
    name = ref(role)
    actor = replace(
        actor_for([1, 1, 1]),
        role=role,
        identity=execution(role, "a", "a").identity,
        context=ref(role + " context"),
        premise=ref(role + " pending"),
    )
    risk = replace(
        r.subject.binding.risk,
        phase="plan" if role == "lead" else "review",
        role=role,
        action=action,
    )
    binding = replace(
        r.subject.binding,
        scope=pin,
        assignment_version=slot,
        actor=name,
        run=request.run,
        pending=actor.premise,
        revision=g.revision(BASE, ()),
        risk=risk,
    )
    question = replace(r.subject.question, actor=actor, revision=binding.revision)
    subject = g.Subject(binding, question, r.subject.facts, None)
    pending = g.Action(request, (scope.Destination(action, TARGET, "direct"),))
    with pytest.raises(HarnessError, match="watch_binding"):
        g.hold_for_watch(
            r.store,
            replace(
                subject, question=replace(question, actor=replace(actor, role="writer"))
            ),
            pending,
            expected=None,
            verifier=r,
        )
    receipt = g.hold_for_watch(r.store, subject, pending, expected=None, verifier=r)
    current = replace(subject, checkpoint=receipt.version)
    r.batch = replace(r.batch, subjects=(current,))
    r.transport.answers = (answer(question),)
    snap = g.Snapshot((current,), BASE, (), r.run, True, initial=role == "lead")
    with patch.object(r, "snapshot", return_value=snap):
        watched = r.consume()
    assert watched.verdict == "allow", watched.reason
    state = r.store.check_current(receipt.version)
    assert state.status == "held" and state.provenance and state.provenance.role == role
    assert state.provenance.actor == name and state.provenance.source == "recorder"
    if foreign_group:
        other = second_group(r)
        other.transport.answers = (answer(question),)
        with patch.object(
            other, "snapshot", return_value=replace(snap, execution=other.run)
        ):
            foreign = other.consume()
        assert foreign.verdict == "hold" and not other.transport.attempts
        return
    check = "check_leadership" if role == "lead" else "check_slot"
    original = getattr(assignment, check)

    def deny_subject(*args: Any, **kwargs: Any) -> assignment.Result:
        if kwargs.get("action") == "assign" or kwargs.get("role") == "reviewer":
            return assignment.Result("hold", "watch_subject_denied")
        return original(*args, **kwargs)

    with (
        patch.object(r, "snapshot", return_value=snap),
        patch.object(assignment, check, side_effect=deny_subject),
    ):
        assert r.consume().reason == "watch_subject_denied"


def test_low_impact_suggestion_is_an_observation(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    r.transport.answers = (
        replace(answer(r.subject.question, "REFUTED"), severity="LOW"),
    )
    watched = r.consume()
    assert watched.verdict == "report" and watched.reason == "refuted"
    assert g.rebuild_watch_state(r.store, GROUP).follow_up == "observe"
    assert r.store.read(p.checkpoint_ref(r.subject.binding)).status == "missing"


@pytest.mark.parametrize(
    "path", ["../other.py", "/private/source.py", "sub//file.py", "source.py\n"]
)
def test_reject_out_of_scope_paths(path: str) -> None:
    with pytest.raises(HarnessError):
        g.attributed_delta(
            frozenset((ref("writer"),)),
            (g.FileChange(path, ref("writer"), None, b"new"),),
        )


def advance_subject(r: Room, *, detail: str = "New evidence") -> None:
    r.subject = r.challenge(r.writer, previous=r.subject, detail=detail)
    r.batch = replace(r.batch, subjects=(r.subject,))
    r.transport.answers = (answer(r.subject.question),)


@pytest.mark.parametrize("where", ["first", "last", "earlier-gap"])
def test_conflict_rolls_back_the_whole_read(tmp_path: Path, where: str) -> None:
    r = Room(tmp_path)
    w, source = feed(21)
    first = source.pages[w.after]
    assert first
    second = source.pages[first.next_position]
    assert second
    x, y = first.items[:2]
    cursor = g.Cursor(
        w.writer, w.environment, w.run, w.after, (g.Pending(w.after, ref("old"), 1),)
    )
    if where == "last":
        row = second.items[0]
        source.pages[first.next_position] = replace(
            second, items=(row, replace(row, summary="conflict"))
        )
    else:
        items = (
            (x, replace(x, summary="conflict"), replace(y, summary=""))
            if where == "first"
            else (replace(x, summary=""), y, replace(y, summary="conflict"))
        )
        source.pages[w.after] = replace(first, items=items)
        source.pages[first.next_position] = replace(
            second, items=(replace(second.items[0], position=first.next_position - 1),)
        )
    read = g.read_activity(source, w, g.WatchBudget(), prior=cursor)
    assert read.cursor == cursor and not read.facts and read.continuation == w
    assert read.gaps == (
        {"conflict", "unavailable"} if where == "earlier-gap" else {"conflict"}
    )
    source.reads.clear()
    r.batch = replace(r.batch, windows=(w,))
    seen = r.consume(source=source)
    assert (
        seen.verdict == "hold" and seen.reason == "activity" and "conflict" in seen.gaps
    )
    assert len(source.reads) == (2 if where == "last" else 1)
    assert not r.transport.attempts and not seen.head


@pytest.mark.parametrize(
    "record",
    [
        "leadership",
        "writer",
        "scope",
        "watcher",
        "watch-scope",
        "watch-parent",
        "checkpoint",
        "head",
    ],
)
def test_file_origin_cannot_authorize_a_watch(tmp_path: Path, record: str) -> None:
    r = Room(tmp_path)
    head = None
    if record == "head":
        head = r.consume().head
        assert head
        advance_subject(r)
        r.transport.attempts.clear()
    pin = {
        "leadership": r.leadership,
        "writer": r.writer.assignment_version,
        "scope": r.writer.intake.scope,
        "watcher": r.watcher.assignment_version,
        "watch-scope": r.watcher.intake.scope,
        "watch-parent": r.watcher.approved.parent,
        "checkpoint": r.subject.checkpoint,
        "head": head,
    }[record]
    assert pin

    def from_file(v: d.View) -> d.View:
        assert v.provenance
        return replace(v, provenance=replace(v.provenance, source="file"))

    assert_denied_view(r, pin, from_file)


def assert_denied_view(
    r: Room, pin: d.VersionRef, alter: Callable[[d.View], d.View]
) -> None:
    check = r.store.check_many
    touched = False

    def changed(pins: tuple[d.VersionRef, ...], **kwargs: Any) -> tuple[d.View, ...]:
        nonlocal touched
        views = check(pins, **kwargs)
        touched |= pin in pins
        return tuple(alter(v) if v.version == pin else v for v in views)

    with patch.object(r.store, "check_many", side_effect=changed):
        seen = r.consume()
    assert touched and seen.verdict == "hold" and not r.transport.attempts, seen.reason


@pytest.mark.parametrize("fault", ["wrong-run", "exclude", "runtime", "degraded"])
def test_subject_authority_on_final_snapshot(tmp_path: Path, fault: str) -> None:
    r = Room(tmp_path, routine=True)
    b = r.subject.binding
    pin = b.assignment_version if fault in ("runtime", "degraded") else b.scope

    def corrupt(v: d.View) -> d.View:
        assert v.provenance
        if fault == "wrong-run":
            return replace(v, provenance=replace(v.provenance, run=ref("other")))
        if isinstance(v.record, d.Scope):
            return replace(v, record=replace(v.record, exclusions=(TARGET,)))
        assert isinstance(v.record, d.Observation)
        body = (
            replace(v.record, runtime=ref("another environment"))
            if fault == "runtime"
            else replace(
                v.record,
                outcome=d.ObservationStatus.DEGRADED,
                coverage=d.Coverage(1, 0),
                gaps=("unknown_capability",),
            )
        )
        return replace(v, record=body)

    assert_denied_view(r, pin, corrupt)


def test_subject_target_subset_requires_exact_refs(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    targets_granted = (TARGET, ref("other"))
    parent = r.grant(
        "grant both",
        replace(r.lead, allowed=("edit",), targets=targets_granted),
        r.writer.assignment.unit,
        ROOT,
    )
    pin = r.grant(
        "wider",
        replace(r.writer.approved, targets=targets_granted, parent=parent),
        r.writer.assignment.unit,
        replace(ROOT, source="delegation", actor=LEAD, role="lead", run=r.writer.run),
    )
    subject = replace(r.subject, binding=replace(r.subject.binding, scope=pin))
    for targets in (None, (), (ref("not in scope"),), (ref("other"),)):
        r.batch = replace(r.batch, subjects=(replace(subject, targets=targets),))
        assert r.consume().verdict == "hold"
    assert not r.transport.attempts
    r.batch = replace(r.batch, subjects=(replace(subject, targets=(TARGET,)),))
    seen = r.consume()
    assert seen.verdict == "allow" and len(r.transport.attempts) == 1, seen.reason


@pytest.mark.parametrize("failure", [False, True])
def test_unusable_snapshot_cannot_authorize_watch(
    tmp_path: Path, failure: bool
) -> None:
    r = Room(tmp_path)
    with patch.object(
        r.store,
        "check_many",
        side_effect=RuntimeError("privatefixture") if failure else None,
        return_value=(),
    ):
        result = r.consume()
    assert (
        result.verdict == "hold"
        and not r.transport.attempts
        and "privatefixture" not in repr(result)
    )


def test_fenced_absence_replays_pending_completion(tmp_path: Path) -> None:
    r = Room(tmp_path)
    w, source = feed(1)
    page = source.pages[w.after]
    assert page
    x = page.items[0]
    source.pages[w.after] = replace(page, items=(replace(x, completed=False),))
    r.batch = replace(r.batch, windows=(w,))
    assert r.consume(source=source).gaps == ("pending",)
    prior = g.rebuild_watch_state(r.store, GROUP)
    advance_subject(r)
    w2 = replace(w, after=w.through, through=w.through + 1)
    completion = Page(w2, (replace(x, revision=2),), w2.through, False, 1)
    source.pages[w2.after] = completion
    r.batch = replace(r.batch, windows=(w2,))
    r.transport.timeout = True
    failed = r.consume(source=source)
    assert failed.head and failed.reason == "timeout", failed.reason
    claim = g.rebuild_watch_state(r.store, GROUP)
    assert claim.before == prior.cursors and not claim.cursors[0].pending
    r.transport.timeout = False
    proof = g.Reconciliation(
        failed.head, "absent", RECORDER, None, ref("delivery fenced")
    )
    permit_proof(r, proof)
    r.batch = replace(r.batch, windows=(replace(w2, through=w2.through + 1),))
    assert r.consume(source=source, proof=proof).reason == "reconcile"
    r.batch = replace(r.batch, windows=(w2,))
    source.pages[w2.after] = replace(
        completion, items=(replace(x, revision=2, summary="changed"),)
    )
    assert r.consume(source=source, proof=proof).reason == "reconcile"
    source.pages[w2.after] = completion
    done = r.consume(source=source, proof=proof)
    assert done.verdict == "allow" and len(r.transport.attempts) == 3, done.reason
    assert r.transport.attempts[-1][0] == r.transport.attempts[-2][0]
    assert r.transport.attempts[-1][1] != r.transport.attempts[-2][1]
    assert not g.rebuild_watch_state(r.store, GROUP).cursors[0].pending


def test_reconciliation_binding_is_group_and_slot_specific(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.timeout = True
    first = r.consume()
    assert first.head
    proof = g.Reconciliation(
        first.head, "confirmed", RECORDER, g.Reply(r.run, r.transport.answers)
    )
    slot = r.watcher.assignment_version
    target = g.reconciliation_target(proof, r.batch, slot)
    req = r.watcher.assignment
    other = replace(req, claims=replace(req.claims, group=ref("other group")))
    changed = replace(r.batch, request=replace(r.watcher, assignment=other))
    assert target != g.reconciliation_target(proof, changed, slot)
    assert target != g.reconciliation_target(
        proof, r.batch, r.writer.assignment_version
    )
    changed = replace(
        r.batch,
        request=replace(r.watcher, assignment_version=r.writer.assignment_version),
    )
    assert target != g.reconciliation_target(proof, changed, slot)
    r.allowed.add((slot, RECORDER.actor, "recorder", "verify", target, RECORDER.run))
    assert not r.verify(
        slot,
        actor=RECORDER.actor,
        role="recorder",
        action="verify",
        target=target,
        run=RECORDER.run,
    )
    assert r.consume(proof=proof).reason == "reconcile"
    permit_proof(r, proof)
    with patch.object(r, "verify", wraps=r.verify) as calls:
        accepted = r.consume(proof=proof)
    assert [
        c.args[0] for c in calls.call_args_list if c.kwargs["role"] == "recorder"
    ] == [r.leadership]
    assert accepted.verdict == "allow" and len(r.transport.attempts) == 1


def test_post_effect_denial_does_not_invent_contradiction(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.batch = replace(r.batch, after_effect=True)
    denied = g.consume_watch(
        r.store, r.batch, verifier=r, capture=r.snapshot, activity=None, transport=None
    )
    assert denied.reason == "transport" and not denied.inspect_effect
    r.transport.answers = ()
    invalid = r.consume()
    assert invalid.verdict == "hold" and not invalid.inspect_effect
    assert not r.consume().inspect_effect


def test_impostor_leadership_cannot_authorize_an_advisory_plan(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    fake = r.grant(
        "other-lead",
        replace(r.lead, exclusions=(r.store.project,)),
        r.store.project,
        ROOT,
    )
    plan = r.grant(
        "plan",
        replace(r.lead, allowed=("plan",), targets=(TARGET,)),
        r.writer.assignment.unit,
        ROOT,
    )
    b = r.subject.binding
    actor = replace(
        r.subject.question.actor,
        role="lead",
        identity=execution("lead", "a", "a").identity,
    )
    binding = replace(
        b,
        scope=plan,
        actor=LEAD,
        run=LEAD_RUN,
        risk=replace(b.risk, phase="plan", action="plan", role="lead"),
        revision=g.revision(BASE, ()),
    )
    question = replace(r.subject.question, actor=actor, revision=binding.revision)
    r.transport.answers = (answer(question),)
    for pin in (fake, r.leadership):
        subject = replace(
            r.subject,
            binding=replace(binding, assignment_version=pin),
            question=question,
        )
        r.batch = replace(r.batch, subjects=(subject,))
        snapshot = g.Snapshot((subject,), BASE, (), r.run, True, initial=True)
        with patch.object(r, "snapshot", return_value=snapshot):
            seen = r.consume()
        if pin == fake:
            assert seen.reason == "authority" and not r.transport.attempts
        else:
            assert seen.verdict == "allow" and len(r.transport.attempts) == 1, (
                seen.reason
            )


def test_intervening_revision_cannot_hide_conflicting_history() -> None:
    window, source = feed(1)
    page = source.pages[window.after]
    assert page
    x = page.items[0]
    source.pages[window.after] = replace(
        page, items=(x, replace(x, revision=2), replace(x, summary="changed"))
    )
    seen = g.read_activity(source, window, g.WatchBudget())
    assert (
        seen.gaps == {"conflict"}
        and seen.cursor
        and seen.cursor.position == window.after
        and not seen.facts
    )


def renew_scope(
    r: Room, req: scope.ScopeRequest, *, run: str | None = None, revoke: bool = False
) -> scope.ScopeRequest:
    old = req.intake.scope
    assert old
    origin = r.store.check_current(old).provenance
    assert origin
    if revoke:
        revoke_scope(r, old)
    prior = old.revision + int(revoke)
    newer = replace(
        old.ref, key=replace(old.ref.key, scope_revision=old.ref.key.scope_revision + 1)
    )
    v = r.store.append(
        d.Event(
            newer,
            ref("renewal" + old.event_id)[:32],
            prior + 1,
            replace(origin, run=run or origin.run),
            req.approved,
        ),
        expected_revision=prior,
    ).version
    r.allowed.add(
        (
            v,
            req.approved.actor,
            req.approved.role,
            v.ref.key.action,
            READ,
            run or req.run,
        )
    )
    return replace(
        req, run=run or req.run, intake=replace(req.intake, scope=v, sources=(v,))
    )


def revoke_scope(r: Room, pin: d.VersionRef | None) -> None:
    assert pin
    r.store.invalidate(
        pin.ref,
        "revoked",
        expected_revision=pin.revision,
        event_id=ref("retire" + pin.event_id)[:32],
        sequence=pin.revision + 1,
        provenance=ROOT,
    )


def terminate_watcher(r: Room) -> int:
    slot = r.watcher.assignment_version
    req = replace(
        r.watcher.assignment, operation="launch", event_id=ref("terminated")[:32]
    )
    event = assignment.Reconciliation(slot, req.destination, "terminated", RECORDER)
    r.permit(req, event)
    result = assignment.reconcile_assignment(r.store, req, event, verifier=r)
    assert result.receipt and result.verdict == "allow", result.reason
    return result.receipt.version.revision


def replace_watcher(r: Room, revision: int) -> None:
    r.run = replace(execution("replacement"), generation=r.run.generation + 1)
    r.watcher = r.setup("replacement", "watcher", "watch", previous_revision=revision)
    r.batch = replace(
        r.batch, request=r.watcher, candidates=(eligible(r.run),), current=r.run
    )
    r.transport.run = r.run


def recorder_only(r: Room, proof: g.Reconciliation) -> g.Result:
    permit_proof(r, proof)
    grants = r.allowed
    r.allowed = {grant for grant in grants if grant[2] == "recorder"}
    calls = len(r.transport.attempts)
    try:
        result = g.consume_watch(
            r.store,
            replace(r.batch, subjects=(), candidates=(), current=None, destinations=()),
            verifier=r,
            capture=lambda: pytest.fail("abort read workspace"),
            activity=None,
            transport=None,
            reconciliation=proof,
        )
    finally:
        r.allowed = grants
    assert (
        len(r.transport.attempts) == calls
        and not result.findings
        and not result.cost.sent
    )
    return result


def abort_proof(
    head: d.VersionRef,
    cause: g.AbortReason = "bad_reply",
    affected: tuple[str, ...] = (),
) -> g.Reconciliation:
    return g.Reconciliation(
        head,
        "aborted",
        RECORDER,
        None,
        cause=cause,
        evidence=ref("recorder failure evidence"),
        affected=affected,
    )


def close_failed(r: Room, proof: g.Reconciliation) -> d.VersionRef:
    before = r.store.check_current(proof.claim).record
    assert isinstance(before, d.Observation)
    done = recorder_only(r, proof)
    assert done.verdict == "hold" and done.reason == "aborted" and done.head, (
        done.reason
    )
    failed = r.store.check_current(done.head)
    record = failed.record
    assert (
        isinstance(record, d.Observation)
        and record.outcome == d.ObservationStatus.FAILED
    )
    assert (
        record.parent == r.leadership
        and record.coverage == before.coverage
        and record.gaps == ("failed",)
    )
    assert (record.runtime, record.venue, record.mode, record.release_id) == (
        before.runtime,
        before.venue,
        before.mode,
        before.release_id,
    )
    assert failed.provenance and failed.provenance.actor == RECORDER.actor
    return done.head


@pytest.mark.parametrize(
    "event",
    [
        "bad_reply",
        "workspace_changed",
        "pin_changed",
        "slot_revoked",
        "scope_retired",
        "transport_error",
    ],
)
def test_failed_turn_to_next_completion(tmp_path: Path, event: g.AbortReason) -> None:
    r = Room(tmp_path)
    released = 0
    original = r.subject

    def drift() -> None:
        nonlocal released
        if event == "workspace_changed":
            r.changes = (replace(r.changes[0], after=b"updated"),)
        elif event == "pin_changed":
            advance_subject(r)
        elif event == "slot_revoked":
            released = terminate_watcher(r)
        elif event == "scope_retired":
            revoke_scope(r, r.watcher.intake.scope)
        elif event == "transport_error":
            raise ConnectionError("privatefixture")

    r.transport.observe = drift
    if event == "bad_reply":
        r.transport.answers = ()
    claim = r.consume()
    r.transport.observe = None
    assert claim.head and claim.verdict == "hold" and len(r.transport.attempts) == 1, (
        claim.reason
    )
    assert "privatefixture" not in repr(claim)
    affected = (
        (original.binding.pending,)
        if event in ("workspace_changed", "pin_changed")
        else ()
    )
    proof = abort_proof(claim.head, event, affected)
    failed = close_failed(r, proof)
    assert (
        recorder_only(r, proof).verdict == "hold"
        and r.store.check_current(failed).status == "current"
    )
    if event == "scope_retired":
        released = terminate_watcher(r)
    if released:
        replace_watcher(r, released)
    if event != "pin_changed":
        advance_subject(
            r,
            detail="Two receipts"
            if event == "workspace_changed"
            else "Fresh observation",
        )
    completed = r.consume()
    assert completed.verdict == "allow" and completed.head, completed.reason
    assert (
        len(r.transport.attempts) == 2
        and len({a[1] for a in r.transport.attempts}) == 2
    )
    assert g.rebuild_watch_state(r.store, GROUP).last == "confirmed"
    assert (
        r.subject.checkpoint
        and r.store.check_current(r.subject.checkpoint).status == "held"
    )


def test_abort_needs_bound_failure_evidence(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.timeout = True
    claim = r.consume()
    assert claim.head
    proof = abort_proof(claim.head, "timeout")
    assert r.consume(proof=proof).verdict == "hold"
    permit_proof(r, proof)
    for wrong in (
        replace(proof, cause="bad_reply"),
        replace(proof, evidence=ref("other")),
        replace(proof, recorder=ROOT),
        replace(proof, evidence=None),
        replace(proof, cause=None),
    ):
        assert r.consume(proof=wrong).verdict == "hold"
        assert r.store.check_current(claim.head).status == "current"
    assert len(r.transport.attempts) == 1
    close_failed(r, proof)


def test_failed_same_input_only_one_reestablished_hold(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.answers = ()
    claim = r.consume()
    assert claim.head
    close_failed(r, abort_proof(claim.head))
    assert r.consume().reason == "aborted"
    assert g.rebuild_watch_state(r.store, GROUP).active[0].retry
    first_pin = r.subject.checkpoint
    assert first_pin
    advance_subject(r, detail="Two receipts")
    r.transport.answers = ()
    second = r.consume()
    assert second.head and second.reason == claim.reason, second.reason
    close_failed(r, abort_proof(second.head))
    (g.watch_directory(r.store, GROUP) / "WATCH_STATE.md").unlink()
    assert not r.store.verify().problems
    assert not g.rebuild_watch_state(r.store, GROUP).active[0].retry
    assert r.consume().verdict == "hold"
    assert len(r.transport.attempts) == 2
    assert unrelated_turn(r).verdict == "allow"
    replace_watcher(r, terminate_watcher(r))
    with pytest.raises(HarnessError, match="watch_replan"):
        advance_subject(r, detail="Two receipts")
    # The store independently fences a caller reusing the original event ID.
    pin = r.subject.checkpoint
    assert pin
    held = r.store.check_current(pin)
    assert held.provenance and isinstance(held.record, d.PremiseCheckpoint)
    with pytest.raises(HarnessError, match="decision_event_reused"):
        p.record_hold(
            r.store,
            d.Event(
                pin.ref,
                first_pin.event_id,
                pin.revision + 1,
                held.provenance,
                held.record,
            ),
            expected=pin,
            request=r.writer,
            destinations=r.action.destinations,
            verifier=r,
        )
    assert r.consume().verdict == "hold"
    assert len(r.transport.attempts) == 3  # Two failed watches plus the unrelated turn.
    advance_subject(r, detail="Actually changed")
    assert r.consume().verdict == "allow"


@pytest.mark.parametrize("turn", ["replacement", "same-slot", "outstanding"])
def test_watch_after_withdrawal_and_reissue(tmp_path: Path, turn: str) -> None:
    r = Room(tmp_path)
    if turn == "outstanding":
        r.transport.answers = ()
    first = r.consume()
    assert first.head and first.verdict == (
        "hold" if turn == "outstanding" else "allow"
    )
    old = r.watcher.intake.scope
    assert old
    r.watcher = renew_scope(r, r.watcher, revoke=True)
    r.batch = replace(r.batch, request=r.watcher)
    before = r.store.check_current(old)
    assert (
        before.invalidation == "withdrawn" and before.version == r.watcher.intake.scope
    )
    assert before.fate and before.fate.interruption
    assert before.fate.interruption.cause == "withdrawn"
    if turn != "outstanding":
        advance_subject(r)
    if turn != "same-slot":
        replace_watcher(r, terminate_watcher(r))
    result = r.consume()
    if turn == "replacement":
        assert result.verdict == "allow", result.reason
        assert result.head and result.head != first.head
        assert result.cost.sent == 1 and len(r.transport.attempts) == 2
        assert (
            g.rebuild_watch_state(r.store, GROUP).slot == r.watcher.assignment_version
        )
    else:
        assert result.verdict == "hold"
        assert result.reason == ("reconcile" if turn == "outstanding" else "rebind")
        assert result.head == first.head
        assert not result.cost.sent and len(r.transport.attempts) == 1


@pytest.mark.parametrize("damage", ["missing", "wrong", "gap"])
def test_retired_parent_needs_exact_history(tmp_path: Path, damage: str) -> None:
    r = Room(tmp_path)
    assert r.consume().verdict == "allow"
    old = r.watcher.intake.scope
    assert old
    renew_scope(r, r.watcher)
    advance_subject(r)
    replace_watcher(r, terminate_watcher(r))
    read = r.store.check_many

    def corrupt(pins: tuple[d.VersionRef, ...]) -> tuple[d.View, ...]:
        views = list(read(pins))
        if old in pins:
            i = pins.index(old)
            if damage == "gap":
                views[i] = d.View("gap", gaps=("busy",), invalidation="withdrawn")
            else:
                fate = views[i].fate
                assert fate
                views[i] = replace(
                    views[i],
                    fate=None
                    if damage == "missing"
                    else replace(fate, pin=r.leadership),
                )
        return tuple(views)

    with patch.object(r.store, "check_many", side_effect=corrupt):
        result = r.consume()
    assert result.verdict == "hold" and len(r.transport.attempts) == 1
    assert result.reason == ("busy" if damage == "gap" else "state")


@pytest.mark.parametrize("retirement", ["renew", "revoke", "ancestor", "expire"])
def test_retired_completed_head_requires_new_slot(
    tmp_path: Path, retirement: str
) -> None:
    r = Room(tmp_path)
    if retirement == "expire":
        r.watcher = replace(
            r.watcher,
            approved=replace(r.watcher.approved, expires=clock.utc_stamp(10**9)),
        )
    r.watcher = renew_scope(r, r.watcher)
    r.batch = replace(r.batch, request=r.watcher)
    done = r.consume()
    assert done.head and done.verdict == "allow", done.reason
    if retirement == "expire":
        r.timer.advance(2)
    elif retirement == "renew":
        r.watcher = renew_scope(r, r.watcher)
        r.batch = replace(r.batch, request=r.watcher)
    else:
        revoke_scope(
            r,
            r.watcher.approved.parent
            if retirement == "ancestor"
            else r.watcher.intake.scope,
        )
    assert g.rebuild_watch_state(r.store, GROUP).last == "confirmed"
    text = (g.watch_directory(r.store, GROUP) / "WATCH_STATE.md").read_text()
    assert '"retired":true' in text and '"usable":false' in text
    assert r.consume().verdict == "hold"
    advance_subject(r)
    assert r.consume().verdict == "hold" and len(r.transport.attempts) == 1
    replace_watcher(r, terminate_watcher(r))
    next_watch = r.consume()
    assert next_watch.verdict == "allow" and next_watch.head, next_watch.reason
    assert (
        next_watch.head.ref.key.scope_revision == 2 and len(r.transport.attempts) == 2
    )


def unrelated_turn(r: Room, *, name: str = "elsewhere") -> g.Result:
    old = (r.batch, r.subject, r.changes, r.transport.answers)
    r.changes = ()
    req = r.setup(name, "writer", "edit")
    r.subject = r.challenge(req)
    r.batch = replace(r.batch, subjects=(r.subject,), windows=(), advisory=False)
    r.transport.answers = (answer(r.subject.question),)
    try:
        return r.consume()
    finally:
        r.batch, r.subject, r.changes, r.transport.answers = old


def test_advisory_survives_renewal_and_unrelated_turn(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    r.transport.answers = ()
    failed = r.consume()
    assert failed.head
    close_failed(r, abort_proof(failed.head))
    assert not g.rebuild_watch_state(r.store, GROUP).active[0].retry
    assert unrelated_turn(r).verdict == "allow"
    r.writer = renew_scope(r, r.writer)
    scope_pin = r.writer.intake.scope
    assert scope_pin
    r.subject = replace(r.subject, binding=replace(r.subject.binding, scope=scope_pin))
    r.batch = replace(r.batch, subjects=(r.subject,))
    r.transport.answers = (answer(r.subject.question),)
    assert r.consume().verdict == "hold" and len(r.transport.attempts) == 2


@pytest.mark.parametrize("loss", ["withdraw", "reissue", "alias", "ancestor"])
def test_cursor_survives_renewal_then_drops_at_revocation(
    tmp_path: Path, loss: str
) -> None:
    r = Room(tmp_path, routine=True)
    w, source = feed(1)
    page = source.pages[w.after]
    assert page
    source.pages[w.after] = replace(
        page, items=(replace(page.items[0], completed=False),)
    )
    r.batch = replace(r.batch, windows=(w,))
    assert r.consume(source=source).verdict == "report"
    req = renew_scope(r, renew_scope(r, r.writer))
    original = r.writer.intake.scope
    successor = req.intake.scope
    assert original and successor
    with patch.object(r.store, "check_many", wraps=r.store.check_many) as snapshots:
        assert unrelated_turn(r).verdict == "allow"
    state = g.rebuild_watch_state(r.store, GROUP)
    (cursor,) = state.cursors
    assert (
        cursor.position == w.through
        and cursor.unresolved == (w.through,)
        and cursor.scope == req.intake.scope
    )
    if loss == "reissue":
        renew_scope(r, req, revoke=True)
    elif loss == "alias":
        r.store.invalidate(
            successor.ref,
            "superseded",
            expected_revision=successor.revision,
            event_id=ref("withdraw-owner")[:32],
            sequence=successor.revision + 1,
            provenance=ROOT,
        )
    else:
        revoke_scope(r, req.approved.parent if loss == "ancestor" else successor)
    assert unrelated_turn(r, name="third").verdict == "report"
    state = g.rebuild_watch_state(r.store, GROUP)
    assert not state.cursors and "rebaseline" in state.gaps
    assert any(
        original in call.args[0] and successor in call.args[0]
        for call in snapshots.call_args_list
    )


def test_abort_preserves_pre_turn_and_recheck_budget(tmp_path: Path) -> None:
    r = Room(tmp_path)
    w, source = feed(1)
    r.batch = replace(r.batch, windows=(w,))
    assert r.consume(source=source).verdict == "allow"
    before = g.rebuild_watch_state(r.store, GROUP)
    advance_subject(r)
    r.batch = replace(r.batch, windows=())
    r.transport.answers = ()
    claim = r.consume()
    assert claim.head and claim.verdict == "hold"
    close_failed(r, abort_proof(claim.head))
    state = g.rebuild_watch_state(r.store, GROUP)
    assert state.cursors == before.cursors and not state.active[0].rechecked
    advance_subject(r)
    assert r.consume().verdict == "allow"
    advance_subject(r, detail="Another change")
    assert r.consume().reason == "replan"


def test_abort_cannot_replace_a_newer_turn(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.timeout = True
    first = r.consume()
    assert first.head
    old = abort_proof(first.head, "timeout")
    close_failed(r, old)
    advance_subject(r)
    newer = r.consume()
    assert newer.head and newer.head != first.head
    assert r.consume(proof=old).verdict == "hold"
    assert r.store.check_current(newer.head).status == "current"
    assert len(r.transport.attempts) == 2


def assert_stable_replan(r: Room, home: Path, reason: str) -> None:
    held = r.subject.checkpoint
    assert held

    def check(attempts: int, head: d.VersionRef | None = None) -> None:
        result = r.consume()
        assert result.verdict == "hold" and result.needs_lead_replan
        assert result.reason == reason and result.head == head
        assert result.cost.sent == 0 and len(r.transport.attempts) == attempts
        assert r.store.check_current(held).version == held

    check(0)
    r.store = room_store(home, r.store.project, r.timer)
    assert not r.store.verify().problems
    check(0)
    other = unrelated_turn(r)
    assert other.verdict == "allow" and other.head
    assert len(r.transport.attempts) == 1
    check(1, other.head)


@pytest.mark.parametrize("history", ["renewed", "reissued", "ancestor"])
def test_action_replan_uses_the_original_grant(tmp_path: Path, history: str) -> None:
    r = Room(tmp_path)
    if history == "ancestor":
        revoke_scope(r, r.writer.approved.parent)
        assert r.subject.checkpoint
        view = r.store.check_current(r.subject.checkpoint)
        assert view.fate and view.fate.interruption
        assert view.fate.interruption.cause == "withdrawn"
    else:
        short = replace(r.writer.approved, expires=clock.utc_stamp(10**9))
        renew_scope(r, replace(r.writer, approved=short), revoke=history == "reissued")
        r.timer.advance(2)
    assert_stable_replan(
        r,
        tmp_path,
        "action-scope-renewed" if history == "renewed" else "action-scope-retired",
    )


@pytest.mark.parametrize("event", ["renewed", "revoked", "expired"])
def test_binding_lost_under_action_scope_change(tmp_path: Path, event: str) -> None:
    r = Room(tmp_path, routine=event == "expired")
    if event == "expired":
        # Pin the first blocking checkpoint to a shorter-lived writer scope.
        short = replace(r.writer.approved, expires=clock.utc_stamp(10**9))
        r.writer = renew_scope(r, replace(r.writer, approved=short))
        advance_subject(r)
        r.batch = replace(r.batch, advisory=False)
    held = r.subject.checkpoint
    assert held
    assert r.store.check_current(held).status == "held"
    if event == "renewed":
        req = renew_scope(r, r.writer)
        assert (
            scope.check_current_scope(
                r.store, req, r.action.destinations, verifier=r
            ).verdict
            == "allow"
        )
        with pytest.raises(HarnessError, match="watch_replan"):
            r.challenge(req, previous=r.subject)
        with pytest.raises(HarnessError, match="premise_invalid"):
            r.challenge(req, previous=r.subject, detail="Fresh observation")
    elif event == "expired":
        r.timer.advance(2)
    else:
        revoke_scope(r, r.writer.intake.scope)
    assert_stable_replan(
        r,
        tmp_path,
        "action-scope-renewed" if event == "renewed" else "action-scope-retired",
    )
    prior = r.store.check_current(held)
    assert prior.version == held and prior.status == "invalidated"


def test_abort_can_retry_only_innocent_peer(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.changes = ()
    advance_subject(r)
    other = r.setup("elsewhere", "writer", "edit")
    peer = r.challenge(other)
    r.batch = replace(r.batch, subjects=(r.subject, peer))
    r.transport.answers = ()
    claim = r.consume()
    assert claim.head and claim.cost.sent == 1, claim.reason
    abort = abort_proof(claim.head, "workspace_changed", (r.subject.binding.pending,))
    closed = close_failed(r, abort)
    old = r.store.check_current(closed).record
    assert isinstance(old, d.Observation) and old.coverage.expected == 2
    with pytest.raises(HarnessError, match="watch_replan"):
        r.challenge(r.writer, previous=r.subject, detail="New evidence")
    fresh = r.challenge(other, previous=peer)
    r.batch = replace(r.batch, subjects=(fresh,))
    r.transport.answers = (answer(fresh.question),)
    seen = r.consume()
    assert seen.verdict == "allow" and len(r.transport.attempts) == 2, seen.reason


def test_withdrawn_group_is_not_a_retired_parent(tmp_path: Path) -> None:
    r = Room(tmp_path)
    first = r.consume()
    assert first.head
    r.store.invalidate(
        first.head.ref,
        "stale_observation",
        expected_revision=first.head.revision,
        event_id=ref("withdraw observation")[:32],
        sequence=first.head.revision + 1,
        provenance=ROOT,
    )
    with pytest.raises(HarnessError, match="watch_state"):
        g.rebuild_watch_state(r.store, GROUP)
    advance_subject(r)
    assert r.consume().reason == "state" and len(r.transport.attempts) == 1


def test_recorder_close_fences_late_reply(tmp_path: Path) -> None:
    r = Room(tmp_path)

    def close_while_running() -> None:
        state = g.rebuild_watch_state(r.store, GROUP)
        assert state.last == "claimed"
        observation = r.store.read_family(
            GROUP, "watch", "observation", ref(json.dumps("watch"))
        )
        assert observation.version
        close_failed(r, abort_proof(observation.version, "timeout"))

    r.transport.observe = close_while_running
    stale = r.consume()
    assert stale.verdict == "hold" and not stale.findings
    assert g.rebuild_watch_state(r.store, GROUP).last == "aborted"
    assert len(r.transport.attempts) == 1


def test_unrecognized_checkpoint_lineage_goes_to_lead(tmp_path: Path) -> None:
    r = Room(tmp_path)
    held = r.subject.checkpoint
    assert held
    prior = r.store.check_current(held)
    assert prior.provenance and isinstance(prior.record, d.PremiseCheckpoint)
    different = p.record_hold(
        r.store,
        d.Event(
            held.ref, ref("independent hold")[:32], 2, prior.provenance, prior.record
        ),
        expected=held,
        request=r.writer,
        destinations=r.action.destinations,
        verifier=r,
    )
    r.subject = replace(
        r.subject,
        checkpoint=different.version,
        question=replace(r.subject.question, generation=2),
    )
    r.batch = replace(r.batch, subjects=(r.subject,))
    assert_stable_replan(r, tmp_path, "replan")


def test_large_sequence_on_legacy_claim_is_a_floor(tmp_path: Path) -> None:
    r = Room(tmp_path)
    append = r.store.append

    def higher(event: d.Event, **kwargs: Any) -> d.Receipt:
        return append(replace(event, sequence=77), **kwargs)

    with patch.object(r.store, "append", side_effect=higher):
        claim = r.consume()
    assert claim.head and claim.verdict == "hold" and not r.transport.attempts
    closed = close_failed(r, abort_proof(claim.head, "pre_send_abort"))
    assert r.store.check_current(closed).sequence == 78
    advance_subject(r)
    done = r.consume()
    assert done.head and r.store.check_current(done.head).sequence == 80


def test_loss_after_terminal_commit_is_rebuilt_without_resend(tmp_path: Path) -> None:
    r = Room(tmp_path)
    original = g.rebuild_watch_state

    def project(store: d.DecisionStore, group: str) -> g.State:
        if r.transport.attempts:
            raise OSError
        return original(store, group)

    with patch.object(g, "rebuild_watch_state", side_effect=project):
        failed = r.consume()
    assert failed.head and failed.head.revision == 2 and failed.verdict == "hold"
    assert g.rebuild_watch_state(r.store, GROUP).last == "confirmed"
    assert r.consume().reason == "duplicate" and len(r.transport.attempts) == 1


def test_after_escalation_before_completion_can_only_abort(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    r.transport.answers = (answer(r.subject.question, "REFUTED"),)
    append = r.store.append
    held: list[d.VersionRef] = []

    def interrupt(event: d.Event, **kwargs: Any) -> d.Receipt:
        if (
            isinstance(event.body, d.Observation)
            and event.body.outcome == d.ObservationStatus.OK
        ):
            raise OSError
        receipt = append(event, **kwargs)
        if isinstance(event.body, d.PremiseCheckpoint):
            held.append(receipt.version)
        return receipt

    with patch.object(r.store, "append", side_effect=interrupt):
        claim = r.consume()
    assert claim.head and claim.verdict == "hold" and len(held) == 1
    proof = g.Reconciliation(
        claim.head, "confirmed", RECORDER, g.Reply(r.run, r.transport.answers)
    )
    permit_proof(r, proof)
    assert r.consume(proof=proof).verdict == "hold"
    close_failed(
        r, abort_proof(claim.head, "pin_changed", (r.subject.binding.pending,))
    )
    assert (
        r.store.check_current(held[0]).status == "held"
        and len(r.transport.attempts) == 1
    )


def second_group(r: Room) -> Room:
    """Independent watch assignment in the same store."""
    other = copy(r)
    other.run = execution("second watcher")
    other.watcher = other.setup(
        "second watcher", "watcher", "watch", group=ref("second group")
    )
    other.batch = replace(
        r.batch,
        request=other.watcher,
        candidates=(eligible(other.run),),
        current=other.run,
    )
    other.transport = Sender(other.run, (answer(r.subject.question),))
    assert (
        scope.check_current_scope(
            r.store, other.watcher, other.batch.destinations, verifier=other
        ).verdict
        == "allow"
    )
    return other


def fail_twice(r: Room) -> None:
    for attempt in (0, 1):
        if attempt:
            advance_subject(r, detail="Two receipts")
        r.transport.answers = ()
        failed = r.consume()
        assert failed.head and failed.cost.sent == 1, failed.reason
        close_failed(r, abort_proof(failed.head))
    assert len(r.transport.attempts) == 2


def test_r3_blocking_budget_survives_advisory_collision(tmp_path: Path) -> None:
    r = Room(tmp_path)
    fail_twice(r)
    blocking = r.batch
    advisory = r.challenge(r.writer, routine=True)
    assert (advisory.binding.evidence, advisory.binding.revision) == (
        r.subject.binding.evidence,
        r.subject.binding.revision,
    )
    r.batch = replace(blocking, subjects=(advisory,), advisory=True)
    denied = r.consume()
    if (
        denied.cost.sent
    ):  # Exercise the original fourth send if the third slipped through.
        assert denied.head
        close_failed(r, abort_proof(denied.head))
    r.batch = blocking
    r.transport.answers = (answer(r.subject.question),)
    again = r.consume()
    print(
        "mode change and replay",
        denied.cost.sent,
        again.cost.sent,
        "total",
        len(r.transport.attempts),
    )
    assert len(r.transport.attempts) == 2
    assert denied.reason == "decision_event_reused" and denied.needs_lead_replan
    assert denied.verdict == again.verdict == "hold"
    assert not denied.cost.sent and not again.cost.sent


def test_r3_advisory_wins_initial_allocation(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    claim = r.consume()
    assert claim.verdict == "allow" and claim.head
    before = r.store.verify().through
    with pytest.raises(HarnessError) as fault:
        r.challenge(r.writer)
    assert fault.value.code == "decision_event_reused"
    assert r.store.verify().through == before
    assert r.store.read(p.checkpoint_ref(r.subject.binding)).status == "missing"
    assert len(r.transport.attempts) == 1


def test_r3_advisory_and_hold_race_share_initial_id(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    barrier = Barrier(2, timeout=45)
    append = r.store.append

    def compete(event: d.Event, **kwargs: Any) -> d.Receipt:
        if isinstance(event.body, d.PremiseCheckpoint) or (
            isinstance(event.body, d.Observation)
            and event.body.outcome == d.ObservationStatus.UNMEASURED
        ):
            barrier.wait()
            try:
                return append(event, **kwargs)
            finally:
                barrier.wait()
        return append(event, **kwargs)

    with (
        patch.object(r.store, "append", side_effect=compete),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        advisory = pool.submit(r.consume)
        writer = pool.submit(r.challenge, r.writer)
        result = advisory.result(timeout=90)
        try:
            blocking = writer.result(timeout=90)
        except HarnessError as exc:
            assert exc.code == "decision_event_reused"
            assert result.verdict == "allow" and result.cost.sent == 1
            assert len(r.transport.attempts) == 1
            return
    assert result.needs_lead_replan and result.reason == "decision_event_reused"
    assert result.verdict == "hold" and not r.transport.attempts
    r.batch = replace(r.batch, advisory=False, subjects=(blocking,))
    r.transport.answers = (answer(blocking.question),)
    assert r.consume().verdict == "allow" and len(r.transport.attempts) == 1


def test_r3_foreign_group_cannot_replay_held_retry(tmp_path: Path) -> None:
    r = Room(tmp_path)
    fail_twice(r)
    other = second_group(r)
    replay = other.consume()
    print(
        "second group",
        replay.reason,
        "total",
        len(r.transport.attempts) + len(other.transport.attempts),
    )
    assert not other.transport.attempts and replay.verdict == "hold"
    assert not replay.cost.sent and replay.head is None
    own = other.setup("second writer", "writer", "edit", group=other.batch.group)
    other.changes = ()
    own_subject = other.challenge(own)
    other.batch = replace(other.batch, subjects=(own_subject,))
    other.transport.answers = (answer(own_subject.question),)
    assert other.consume().verdict == "allow"


def test_r3_concurrent_groups_cannot_share_even_one_batch_member(
    tmp_path: Path,
) -> None:
    r = Room(tmp_path)
    other = second_group(r)
    writer = other.setup("second writer", "writer", "edit", group=other.batch.group)
    peer = other.challenge(writer)
    other.batch = replace(other.batch, subjects=(peer, r.subject))
    other.transport.answers = (answer(peer.question), answer(r.subject.question))
    ready, resume = Event(), Event()
    capture = r.snapshot

    def pause_after_pins() -> g.Snapshot:
        ready.set()
        assert resume.wait(45)
        return capture()

    with (
        patch.object(r, "snapshot", side_effect=pause_after_pins),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        first = pool.submit(r.consume)
        try:
            assert ready.wait(45)
            foreign = other.consume()
        finally:
            resume.set()
        owner = first.result(timeout=90)
    assert owner.verdict == "allow" and len(r.transport.attempts) == 1
    assert foreign.verdict == "hold" and not other.transport.attempts


def alternate_action(r: Room) -> scope.ScopeRequest:
    req = r.writer
    unit = req.assignment.unit
    direct = replace(r.lead, allowed=("test",), targets=(TARGET,))
    parent = r.grant("test original", direct, unit, ROOT)
    body = replace(req.approved, allowed=("test",), parent=parent)
    pin = r.grant(
        "test actual",
        body,
        unit,
        replace(ROOT, source="delegation", actor=LEAD, role="lead", run=req.run),
    )
    r.allowed.add((pin, body.actor, body.role, "test", READ, req.run))
    return replace(
        req,
        intake=replace(req.intake, action="test", scope=pin, sources=(pin,)),
        approved=body,
    )


@pytest.mark.parametrize("sibling", ["action", "unit", "advisory"])
def test_r3_held_retry_survives_same_pending_peer(tmp_path: Path, sibling: str) -> None:
    r = Room(tmp_path)
    fail_twice(r)
    original = r.batch
    if sibling == "action":
        req = alternate_action(r)
    elif sibling == "unit":
        req = r.setup("another unit", "writer", "edit")
        r.changes = ()
    else:
        req = r.writer
    peer = r.challenge(
        req,
        routine=sibling == "advisory",
        pending=r.subject.binding.pending,
        detail="Different fact",
    )
    r.batch = replace(r.batch, subjects=(peer,), advisory=sibling == "advisory")
    failed = r.consume()
    assert failed.head and failed.cost.sent == 1, failed.reason
    close_failed(r, abort_proof(failed.head))
    active = g.rebuild_watch_state(r.store, GROUP).active
    (g.watch_directory(r.store, GROUP) / "WATCH_STATE.md").unlink()
    r.store = room_store(tmp_path, r.store.project, r.timer)
    assert not r.store.verify().problems
    r.batch = original
    r.changes = (g.FileChange("one.py", ref("writer"), b"before", b"change"),)
    r.transport.answers = (answer(r.subject.question),)
    again = r.consume()
    print(
        "after peer",
        sibling,
        "total",
        len(r.transport.attempts),
        "original",
        len(r.transport.attempts) - 1,
    )
    assert len(r.transport.attempts) == 3 and not again.cost.sent
    assert again.verdict == "hold"
    assert {a.checkpoint for a in active} == {
        r.subject.checkpoint,
        peer.checkpoint or peer.binding.scope,
    }
    assert not next(a.retry for a in active if a.checkpoint == r.subject.checkpoint)


def test_r3_same_pending_action_completion_is_exact(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.answers = ()
    original = r.consume()
    assert original.head
    close_failed(r, abort_proof(original.head))
    edit = r.subject
    peer = r.challenge(alternate_action(r))
    r.batch = replace(r.batch, subjects=(peer,))
    r.transport.answers = (answer(peer.question),)
    assert r.consume().verdict == "allow"
    active = {a.checkpoint: a for a in g.rebuild_watch_state(r.store, GROUP).active}
    assert edit.checkpoint and peer.checkpoint
    assert active[edit.checkpoint].retry and not active[edit.checkpoint].finding
    assert active[peer.checkpoint].finding and not active[peer.checkpoint].retry
    advance_subject(r, detail="Two receipts")
    assert r.consume().verdict == "allow"


def absence(r: Room, claim: g.Result) -> g.Reconciliation:
    assert claim.head and claim.cost.sent == 1
    proof = g.Reconciliation(claim.head, "absent", RECORDER, None, ref("sender fenced"))
    permit_proof(r, proof)
    return proof


@pytest.mark.parametrize("advisory", [False, True])
def test_r3_one_fenced_replacement_only(tmp_path: Path, advisory: bool) -> None:
    r = Room(tmp_path, routine=advisory)
    r.transport.timeout = True
    first = r.consume()
    replacement = r.consume(proof=absence(r, first))
    assert replacement.head and replacement.reason == "timeout"
    (a, b) = r.transport.attempts
    assert a[0] == b[0] and a[1] != b[1]
    (g.watch_directory(r.store, GROUP) / "WATCH_STATE.md").unlink()
    r.store = room_store(tmp_path, r.store.project, r.timer)
    assert not r.store.verify().problems
    denied = r.consume(proof=absence(r, replacement))
    assert denied.head == replacement.head and not denied.cost.sent, denied.reason
    assert denied.verdict == "hold" and len(r.transport.attempts) == 2
    close_failed(r, abort_proof(replacement.head, "timeout"))
    assert not g.rebuild_watch_state(r.store, GROUP).active[0].retry
    if not advisory:
        with pytest.raises(HarnessError, match="watch_replan"):
            advance_subject(r, detail="Two receipts")


def test_r3_abort_after_replacement_cannot_allocate_retry(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.timeout = True
    replacement = r.consume(proof=absence(r, r.consume()))
    assert replacement.head and replacement.cost.sent == 1
    close_failed(r, abort_proof(replacement.head, "timeout"))
    with pytest.raises(HarnessError, match="watch_replan"):
        advance_subject(r, detail="Two receipts")
    assert len(r.transport.attempts) == 2
    assert not g.rebuild_watch_state(r.store, GROUP).active[0].retry


@pytest.mark.parametrize("mixed", [False, True])
def test_r3_retry_disallows_fenced_replacement(tmp_path: Path, mixed: bool) -> None:
    r = Room(tmp_path)
    r.transport.timeout = True
    first = r.consume()
    assert first.head
    close_failed(r, abort_proof(first.head, "timeout"))
    advance_subject(r, detail="Two receipts")
    if mixed:
        peer = r.challenge(r.setup("other", "writer", "edit"))
        r.batch = replace(r.batch, subjects=(peer, r.subject))
    retry = r.consume()
    denied = r.consume(proof=absence(r, retry))
    assert len(r.transport.attempts) == 2 and not denied.cost.sent
    assert denied.head == retry.head and retry.head and denied.verdict == "hold"
    close_failed(r, abort_proof(retry.head, "timeout"))
    active = g.rebuild_watch_state(r.store, GROUP).active
    assert {a.writer for a in active if a.retry} == ({ref("other")} if mixed else set())


def test_r3_abort_and_absence_compete_on_exact_claim(tmp_path: Path) -> None:
    r = Room(tmp_path)
    r.transport.timeout = True
    first = r.consume()
    assert first.head
    retry = absence(r, first)
    abort = abort_proof(first.head, "timeout")
    permit_proof(r, abort)
    barrier = Barrier(2, timeout=45)
    append = r.store.append

    def race(event: d.Event, **kwargs: Any) -> d.Receipt:
        barrier.wait()
        try:
            return append(event, **kwargs)
        finally:
            barrier.wait()

    with (
        patch.object(r.store, "append", side_effect=race),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        a = pool.submit(r.consume, proof=abort)
        b = pool.submit(r.consume, proof=retry)
        closed = a.result(timeout=90)
        replay = b.result(timeout=90)
    state = g.rebuild_watch_state(r.store, GROUP)
    if state.last == "aborted":
        assert (
            closed.reason == "aborted"
            and not replay.cost.sent
            and state.active[0].retry
        )
        advance_subject(r, detail="Two receipts")
        assert r.consume().cost.sent == 1
    else:
        assert state.last == "claimed" and replay.head and replay.cost.sent == 1
        close_failed(r, abort_proof(replay.head, "timeout"))
    assert len(r.transport.attempts) == 2


def writer_window(r: Room, name: str) -> tuple[Window, Activity]:
    r.changes = ()
    req = r.setup(name, "writer", "edit")
    subject = r.challenge(req)
    original, source = feed(1)
    w = replace(original, writer=subject.binding.actor, run=subject.binding.run)
    page = source.pages[w.after]
    assert page
    source.pages[w.after] = replace(page, window=w)
    r.batch = replace(
        r.batch, subjects=(subject,), windows=(w,), decisive_activity=True
    )
    r.transport.answers = (answer(subject.question),)
    return w, source


@pytest.mark.parametrize("changed", ["run", "actor"])
@pytest.mark.parametrize("decisive", [False, True])
def test_r3_superseded_writer_cursor_rebaselines(
    tmp_path: Path, changed: str, decisive: bool
) -> None:
    r = Room(tmp_path)
    w, source = feed(1)
    page = source.pages[w.after]
    assert page
    source.pages[w.after] = replace(
        page, items=(replace(page.items[0], completed=False),)
    )
    r.batch = replace(r.batch, windows=(w,))
    assert r.consume(source=source).verdict == "report"
    assert g.rebuild_watch_state(r.store, GROUP).cursors[0].unresolved == (w.through,)
    retained: set[str] = set()
    if decisive:
        kept, other = writer_window(r, "kept")
        assert r.consume(source=other).verdict == "allow"
        retained.add(kept.writer)
    if changed == "run":
        renew_scope(r, r.writer, run=ref("writer-run-2"))
    else:
        renew_scope(
            r,
            replace(
                r.writer,
                approved=replace(r.writer.approved, actor=ref("replacement-writer")),
            ),
        )
    before = len(r.transport.attempts)
    if decisive:
        fresh, activity = writer_window(r, "next")
        retained.add(fresh.writer)
        result = r.consume(source=activity)
    else:
        result = unrelated_turn(r)
    print("supersession", changed, decisive, result.reason, result.cost.sent)
    assert result.verdict == "report" and result.gaps == ("rebaseline",)
    assert result.cost.sent == 1 and len(r.transport.attempts) == before + 1
    assert not r.store.verify().problems
    state = g.rebuild_watch_state(r.store, GROUP)
    assert {c.writer for c in state.cursors} == retained and state.gaps == result.gaps
    assert (
        "rebaseline"
        in (g.watch_directory(r.store, GROUP) / "WATCH_STATE.md").read_text()
    )
    r.batch = replace(r.batch, decisive_activity=False)
    assert unrelated_turn(r, name="later").verdict == "allow"


@pytest.mark.parametrize("abort", [False, True])
def test_r3_historical_rebaseline_survives_recovery(
    tmp_path: Path, abort: bool
) -> None:
    r = Room(tmp_path)
    w, source = feed(1)
    r.batch = replace(r.batch, windows=(w,))
    assert r.consume(source=source).verdict == "allow"
    renew_scope(r, r.writer, run=ref("another run"))
    _, activity = writer_window(r, "next")
    r.transport.timeout = True
    claim = r.consume(source=activity)
    assert claim.head and claim.gaps == ("rebaseline",) and claim.cost.sent
    if abort:
        close_failed(r, abort_proof(claim.head, "timeout"))
    else:
        r.transport.timeout = False
        result = r.consume(proof=absence(r, claim), source=activity)
        assert result.verdict == "report" and result.cost.sent == 1
        assert r.transport.attempts[-1][0] == r.transport.attempts[-2][0]
    assert g.rebuild_watch_state(r.store, GROUP).gaps == ("rebaseline",)


def test_r3_real_denial_and_packet_faults(tmp_path: Path) -> None:
    r = Room(tmp_path)
    w, source = feed(1)
    page = source.pages[w.after]
    assert page
    r.batch = replace(r.batch, windows=(w,))
    source.pages[w.after] = replace(
        page, items=(replace(page.items[0], summary="private" + "fixture"),)
    )
    denied = r.consume(source=source)
    assert denied.reason == "watch_private" and denied.gaps == ("packet",)
    assert denied.verdict == "hold" and not denied.head and not r.transport.attempts


@pytest.mark.parametrize("stage", ["packet", "capture", "verifier"])
@pytest.mark.parametrize(
    "code", ["watch_custom_code", "watch_action_scope_renewed", "act_boom", None]
)
def test_r3_error_identity(tmp_path: Path, stage: str, code: str | None) -> None:
    r = Room(tmp_path)
    target: Any = leak if stage == "packet" else r
    field_name = {"packet": "scan_fields", "capture": "snapshot", "verifier": "verify"}[
        stage
    ]
    proof = None
    before = 0
    if stage == "verifier":
        r.transport.timeout = True
        first = r.consume()
        assert first.head
        proof = abort_proof(first.head, "timeout")
        permit_proof(r, proof)
        before = 1
    error = HarnessError(code) if code else RuntimeError("unreported text")
    with patch.object(target, field_name, side_effect=error):
        result = r.consume(proof=proof)
    assert result.verdict == "hold" and result.reason == (code or "unavailable")
    assert result.gaps == (("packet",) if stage == "packet" else ())
    assert "unreported text" not in repr(result)
    assert not result.cost.sent and len(r.transport.attempts) == before


@pytest.mark.parametrize(
    "stage",
    ["check_slot", "check_current_scope", "leadership_target", "check_leadership"],
)
@pytest.mark.parametrize("code", ["watch_auth_denied", "old-lead", None])
def test_r3_upstream_hold_reason(tmp_path: Path, stage: str, code: str | None) -> None:
    r = Room(tmp_path)
    proof = None
    if stage in ("leadership_target", "check_leadership"):
        r.transport.timeout = True
        first = r.consume()
        assert first.head
        proof = abort_proof(first.head, "timeout")
        permit_proof(r, proof)
    fallback = {
        "check_slot": "actor",
        "check_current_scope": "authority",
        "leadership_target": "reconcile",
        "check_leadership": "authority",
    }[stage]
    if stage == "check_current_scope":
        with patch.object(scope, stage, return_value=scope.ScopeResult("hold", code)):
            result = r.consume()
    else:
        original = getattr(assignment, stage)

        def denied(*args: Any, **kwargs: Any) -> Any:
            if stage == "check_slot" and kwargs.get("role") != "writer":
                return original(*args, **kwargs)
            return assignment.Result("hold", code)

        with patch.object(assignment, stage, side_effect=denied):
            result = r.consume(proof=proof)
            if stage == "leadership_target" and proof and code:
                with pytest.raises(HarnessError) as fault:
                    g.reconciliation_target(
                        proof, r.batch, r.watcher.assignment_version
                    )
                assert fault.value.code == code.replace("-", "_")
    assert result.verdict == "hold" and result.reason == (code or fallback)
    assert not result.cost.sent and len(r.transport.attempts) == int(proof is not None)


@pytest.mark.parametrize("kind", ["timeout", "watch_deadline", "bare", "runtime"])
def test_r3_transport_fault_always_spends_claim(tmp_path: Path, kind: str) -> None:
    r = Room(tmp_path)

    def fault() -> None:
        if kind == "bare":
            raise TimeoutError("unreported text")
        if kind == "runtime":
            raise RuntimeError("unreported text")
        raise HarnessError(kind)

    r.transport.observe = fault
    result = r.consume()
    assert result.verdict == "hold" and result.head and result.cost.sent == 1
    state = g.rebuild_watch_state(r.store, GROUP)
    view = r.store.check_current(result.head)
    assert state.last == "claimed" and state.follow_up == "reconcile"
    assert (
        isinstance(view.record, d.Observation)
        and view.record.outcome == d.ObservationStatus.UNMEASURED
    )
    assert (
        not state.active[0].retry and state.active[0].checkpoint == r.subject.checkpoint
    )
    r.transport.observe = None
    assert not r.store.verify().problems
    replay = r.consume()
    assert (
        replay.reason == "reconcile"
        and replay.head == result.head
        and not replay.cost.sent
    )
    assert (
        g.rebuild_watch_state(r.store, GROUP) == state
        and len(r.transport.attempts) == 1
    )
    assert "unreported text" not in repr(result)
    assert result.reason == ("unavailable" if kind in ("runtime", "bare") else kind)
    close_failed(
        r,
        abort_proof(result.head, "timeout" if kind == "timeout" else "transport_error"),
    )
    advance_subject(r, detail="Two receipts")
    assert r.consume().verdict == "allow" and len(r.transport.attempts) == 2


@pytest.mark.parametrize("stage", ["property", "page"])
@pytest.mark.parametrize("code", ["act_boom", "watch_activity", None])
def test_r3_activity_fault_discards_provisional_updates(
    tmp_path: Path, stage: str, code: str | None
) -> None:
    r = Room(tmp_path)
    w, source = feed(21)
    r.batch = replace(r.batch, windows=(w,))
    prior = g.Cursor(w.writer, w.environment, w.run, w.after, (), r.writer.intake.scope)
    error = HarnessError(code) if code else RuntimeError("unreported text")

    class Fault:
        @property
        def consuming(self) -> bool:
            if stage == "property":
                raise error
            return False

        def read(self, window: Window, *, limit: int) -> Page | None:
            if window.after != w.after:
                raise error
            return source.read(window, limit=limit)

    fault: Any = Fault()
    read = g.read_activity(fault, w, r.batch.budget, prior=prior)
    assert read.gaps == {code or "unavailable"}
    assert read.cursor == prior and not read.facts and read.continuation == w
    assert (read.pages, read.tool_bytes) == ((0, 0) if stage == "property" else (2, 20))
    result = r.consume(source=fault)
    assert result.verdict == "hold" and result.reason == (code or "unavailable")
    assert result.gaps == (result.reason,) and not r.transport.attempts
    assert "unreported text" not in repr((read, result))


def test_r3_invalid_activity_inputs_fail_closed() -> None:
    w, source = feed(1)
    missing: Any = None
    invalid: Any = object()
    for window, budget, prior in (
        (missing, g.WatchBudget(), None),
        (w, missing, None),
        (w, g.WatchBudget(), invalid),
    ):
        seen = g.read_activity(source, window, budget, prior=prior)
        assert not seen.facts and seen.gaps == {"unavailable"} and not source.reads


@pytest.mark.parametrize(
    ("broken", "pages", "tool_bytes"),
    [("window", 0, 0), ("cursor", 0, 0), ("page", 1, 0), ("item", 1, 1)],
)
def test_activity_uninitialized_fact(broken: str, pages: int, tool_bytes: int) -> None:
    window, source = feed(1)
    prior = None
    if broken == "window":
        window = Window.__new__(Window)
    elif broken == "cursor":
        prior = g.Cursor.__new__(g.Cursor)
    elif broken == "page":
        source.pages[window.after] = Page.__new__(Page)
    else:
        page = source.pages[window.after]
        assert page
        source.pages[window.after] = replace(page, items=(Item.__new__(Item),))

    seen = g.read_activity(
        source if pages else None, window, g.WatchBudget(), prior=prior
    )
    assert seen == g.ActivityResult(
        None,
        (),
        pages,
        tool_bytes,
        frozenset({"unavailable"}),
        False,
        None,
        "unavailable",
    )
    assert len(source.reads) == pages


def test_activity_cursor_fault_preserves_code() -> None:
    window, source = feed(1)
    with patch.object(g, "Cursor", side_effect=HarnessError("watch_cursor_fault")):
        seen = g.read_activity(source, window, g.WatchBudget())
    assert seen == g.ActivityResult(
        None,
        (),
        1,
        1,
        frozenset({"watch_cursor_fault"}),
        False,
        None,
        "watch_cursor_fault",
    )


def test_activity_cursor_interrupt_propagates() -> None:
    window, source = feed(1)
    with (
        patch.object(g, "Cursor", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        g.read_activity(source, window, g.WatchBudget())


@pytest.mark.parametrize("stage", ["missing", "property", "reserve", "ready"])
@pytest.mark.parametrize("code", ["watch_route_error", None])
def test_r3_reservation_fault_never_launches(
    tmp_path: Path, stage: str, code: str | None
) -> None:
    r = Room(tmp_path)
    request = replace(r.watcher.assignment, operation="launch")
    selection = watch.select_watcher(
        (r.subject.question.actor,), (eligible(r.run, fresh=True),)
    )
    receipt = d.Receipt(r.watcher.assignment_version, False, 0, False)
    error = HarnessError(code) if code else RuntimeError("unreported text")

    class BrokenSelection:
        @property
        def chosen(self) -> watch.Execution:
            raise error

    selected: Any = (
        None
        if stage == "missing"
        else BrokenSelection()
        if stage == "property"
        else selection
    )
    with (
        patch.object(
            assignment,
            "reserve_assignment",
            return_value=assignment.Result("allow", receipt=receipt, launch=True),
            side_effect=error if stage == "reserve" else None,
        ) as reserve,
        patch.object(
            assignment, "check_current_assignment", side_effect=error
        ) as ready,
    ):
        result = g.reserve_watcher(r.store, request, selected, verifier=r)
    assert result.verdict == "hold" and not result.launch
    assert result.reason == (code if code and stage != "missing" else "unavailable")
    assert result.receipt == (receipt if stage == "ready" else None)
    assert reserve.call_count == int(
        stage in ("reserve", "ready")
    ) and ready.call_count == int(stage == "ready")
    assert "unreported text" not in repr(result)


def test_r3_interrupts_propagate(tmp_path: Path) -> None:
    r = Room(tmp_path)
    w, source = feed(1)
    with (
        patch.object(source, "read", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        g.read_activity(source, w, r.batch.budget)
    selected = watch.select_watcher(
        (r.subject.question.actor,), (eligible(r.run, fresh=True),)
    )
    with (
        patch.object(assignment, "reserve_assignment", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        g.reserve_watcher(
            r.store,
            replace(r.watcher.assignment, operation="launch"),
            selected,
            verifier=r,
        )
    with (
        patch.object(r, "snapshot", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        r.consume()


def test_r3_advisory_requires_own_action_group(tmp_path: Path) -> None:
    r = Room(tmp_path, routine=True)
    other = second_group(r)
    denied = other.consume()
    assert denied.verdict == "hold" and not other.transport.attempts and not denied.head
    assert r.consume().verdict == "allow"


@pytest.mark.parametrize(
    "bad", ["version", "source", "missing", "gap", "record", "race"]
)
def test_r3_cursor_successor_must_be_verified(tmp_path: Path, bad: str) -> None:
    r = Room(tmp_path)
    w, source = feed(1)
    r.batch = replace(r.batch, windows=(w,))
    assert r.consume(source=source).verdict == "allow"
    replacement = renew_scope(r, r.writer, run=ref("writer-run-2")).intake.scope
    assert replacement
    _, source = writer_window(r, "next")
    check = r.store.check_many

    def changed(pins: tuple[d.VersionRef, ...], **kwargs: Any) -> tuple[d.View, ...]:
        if replacement not in pins:
            return check(pins, **kwargs)
        if bad == "race":
            revoke_scope(r, replacement)
            return check(pins, **kwargs)
        views = list(check(pins, **kwargs))
        i = pins.index(replacement)
        v = views[i]
        assert v.provenance
        if bad == "version":
            views[i] = replace(v, version=r.writer.intake.scope)
        elif bad == "source":
            views[i] = replace(v, provenance=replace(v.provenance, source="file"))
        elif bad == "record":
            views[i] = replace(v, record=None)
        elif bad == "gap":
            views[i] = d.View("gap", gaps=("busy",))
        else:
            views[i] = d.View("missing")
        return tuple(views)

    with patch.object(r.store, "check_many", side_effect=changed):
        result = r.consume(source=source)
    assert (
        result.verdict == "hold"
        and not result.cost.sent
        and "rebaseline" not in result.gaps
    )
    assert len(r.transport.attempts) == 1
