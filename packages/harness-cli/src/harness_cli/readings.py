import argparse
import json
import os
import re
import shlex
import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from harness_core import (
    consult,
    desk,
    fresh_readers,
    handed,
    kept_messages,
    landing,
    neighbours,
    older,
    own_changes,
    parity,
    paths,
    promised,
    radar,
    reach,
    readings,
    ready_hand,
    receipts,
    running,
    screen,
    threads,
    ui_proof,
    ways_found,
    who_hears,
    who_read,
    words,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import Repository
from harness_core.leak.review import WorkspaceScan
from harness_core.neighbours import Row
from harness_core.readings import Piece, Reading
from harness_core.threads import Address

type Said = tuple[Row, list[str]]

NAMES: Final = 30
ANYBODY: Final = ("stop", "go-on", "who-read", "return")
_DEFAULT: Final = "By default, each new hand-in with a commit gets an available reader under [review]. You have three minutes to assign one by hand first. Repairs go back to the original open reader. When a completed review is confirmed closed, one fresh independent reader gets the orders, findings and both revisions automatically. A busy reader waits."


def add(sub: Any) -> Mapping[str, Any]:
    review = sub.add_parser(
        "review-only",
        allow_abbrev=False,
        help="inspect a reserved first review under publication objections",
        description="Inspect first. The issuing captain confirms the exact objections with --publication-only and the inspection ID. "
        "Then the project lead inspects the same order and gives --allow-review with that ID. Neither decision allows publication.",
    )
    review.add_argument("origin", metavar="MACHINE", help="the writer's environment ID")
    review.add_argument("writer", metavar="WRITER", help="the writer's full thread ID")
    review.add_argument("tip", metavar="TIP", help="the full commit handed in")
    review.add_argument("order", metavar="ORDER", help="the eight-character reservation ID")
    review.add_argument("objections", metavar="OBJECTION", nargs="+", help="all publication objection IDs for this unit, in sorted order")
    decision = review.add_mutually_exclusive_group()
    decision.add_argument(
        "--publication-only", default="", metavar="INSPECTION", help="as the issuing captain, confirm that these objections allow this review"
    )
    decision.add_argument("--allow-review", default="", metavar="INSPECTION", help="as the project lead, authorize this reserved review only")
    low = sub.add_parser("check-low", allow_abbrev=False, help="as the subject captain, inspect an exact LOW correction to an independent GO")
    low.add_argument("unit", metavar="UNIT")
    low.add_argument("writer", metavar="WRITER", help="the writer's full thread ID")
    low.add_argument("tip", metavar="TIP", help="the full commit handed in")
    low.add_argument(
        "--only",
        nargs="+",
        metavar="INSPECTION_OR_HUNK",
        help="affirm the entire inspected change fixes only those LOW findings. Give the inspection ID followed by 1=FINDING 2=FINDING ... in hunk order. Use + for several findings in a hunk.",
    )
    plan = sub.add_parser("plan", allow_abbrev=False, help="as a lead: who reads what is ready", description=_DEFAULT)
    how = plan.add_mutually_exclusive_group()
    how.add_argument("--reader", default="", metavar="TARGET", help="any, for whoever can begin now. Or as JSON, the target that T3's delegate_task takes")
    how.add_argument("--with", dest="joined", default="", metavar="UNIT", help="it is read together with this one")
    how.add_argument("--nobody", action="store_true", help="waive review, which can let the change land even while a manual review is pending")
    plan.add_argument("--unit", action="append", default=[], help="only for this one. Without it for all of yours")
    plan.add_argument(
        "--successor",
        nargs=4,
        metavar=("FIX", "SOURCE", "TIP", "CAPTAIN"),
        help="optional project lead appointment for one exact closed FIX with --unit and a named --reader. Give both full commits. Automatic replacement needs no appointment.",
    )
    stop = sub.add_parser(
        "stop", allow_abbrev=False, help="drop a piece by its name: it leaves every desk and the page. Without a name no reader begins any more"
    )
    on = sub.add_parser("go-on", allow_abbrev=False, help="readers may begin again, with new rounds")
    for one in (stop, on):
        one.add_argument("units", nargs="*", metavar="UNIT", help="without a name: all")
    for one in (plan, stop, on):
        one.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    who = sub.add_parser("who-read", allow_abbrev=False, help="which of these commits have a reader's yes. End code 0 if all have one")
    who.add_argument("commits", nargs="*", metavar="COMMIT", help="or a range, BASE..TIP, in the repository where you stand")
    who.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"check-low": _check_low, "plan": _plan, "stop": _stop, "go-on": _go_on, "who-read": _who_read, "review-only": _review_only}


def _review_only(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    from harness_core import review_objections
    from harness_core.neighbours_list import digest

    try:
        scope = review_objections.decide(state, mine, opts.origin, opts.writer, opts.tip, opts.order, opts.objections, opts.publication_only, opts.allow_review)
    except desk.No:
        raise
    except readings.broken():
        raise desk.No("reading_objection", "The reservation or a decision could not be confirmed. Check again before taking action.") from None
    inspection = digest(scope)
    action = "inspected"
    if opts.publication_only:
        action = "captain confirmed"
    if opts.allow_review:
        action = "lead instructed"
    return {"ok": True, "inspection": inspection, "decision": action, **scope}, [
        f"{scope['unit']} · {scope['tip']} · order {scope['order']} on {scope['machine']} in project {scope['project']}",
        *(
            f"{role} on {machine} · {thread}"
            for role, (machine, thread) in (
                ("Writer", neighbours.address(scope["writer"])),
                ("Captain", neighbours.address(scope["captain"])),
                ("Project lead", neighbours.address(scope["lead"])),
            )
        ),
        *(f"Objection {key} · version {value}" for key, value in sorted(scope["versions"].items())),
        f"Inspection {inspection} · {action}. The scheduler verifies both decisions before delivery. Every publication objection stays in effect.",
    ]


def _check_low(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    from harness_core import review_captain

    try:
        result = review_captain.check(state, mine, opts.unit, opts.writer, opts.tip, opts.only)
    except desk.No:
        raise
    except readings.broken():
        raise desk.No("reading_low", "The full change or its evidence is unavailable. Check the repository and the writer’s machine.") from None
    if opts.only:
        return {"ok": True, **result}, [f"Recorded your LOW check of {opts.tip}. Automatic landing will verify it again."]
    return {"ok": True, **result}, [
        f"{opts.unit} by {opts.writer}, {result['base']}..{opts.tip}",
        *result["findings"],
        result["diff"],
        f"Inspection {result['inspection']}. Only if every change fixes these findings, repeat with --only followed by the inspection ID and 1=FINDING 2=FINDING ... for every hunk. Other changes need independent review.",
    ]


def comparison(sub: Any) -> Mapping[str, Any]:
    recover = sub.add_parser(
        "return",
        allow_abbrev=False,
        help="as project lead, recover one nominated comparison from its original writer",
        description="Use the original desk key and submission time. Only the current project lead can request a return at the designated checkout.",
        epilog="The nomination is JSON with repo, key, at, unit, ticket, branch, writer, captain, lead and scope. Each actor is an array of environment and thread IDs. "
        "Scope contains base, tip, tree and commits, the full commit IDs from the first change through the tip in order. A retry must match all fields.",
    )

    how = recover.add_mutually_exclusive_group(required=True)
    how.add_argument("--nomination", type=Path, help="local file naming the original submission, assignment and exact ordered Git range")
    how.add_argument("--peer", action="store_true", help=argparse.SUPPRESS)
    recover.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"return": _comparison}


def _comparison(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    import subprocess

    from harness_core import desk_return, shared

    try:
        if opts.peer:
            desk_return.serve()
            raise SystemExit(0)
        with opts.nomination.open("rb") as file:
            body = file.read(shared.LARGEST + 1)
        desk_return.require(len(body) <= shared.LARGEST)
        result = desk_return.request(paths.resolve(), mine, json.loads(body))
        return result, [f"{result['key']} at {result['at']} · {result['tip']} · {result['state']}"]
    except (*readings.broken(), ImportError, AttributeError, subprocess.SubprocessError):
        raise desk.No("return_wait", desk_return.WAIT) from None


def _range_context(
    state: Path,
    repo: Path,
    below: Sequence[str],
    votes: Sequence[who_read.Word],
    reads: readings.Known,
    answered: set[tuple[str, str]],
    found: Mapping[str, who_read.Answer],
    expired: Collection[str] | None = (),
) -> dict[str, tuple[who_read.Answer, list[who_read.Word]]]:
    from harness_core import live

    refusals = {w for one in found.values() if one.state in (who_read.LOOK, who_read.YES) for w in one.words if not w.yes and w.order}
    if not refusals or parity.history_cut(repo) or not (line := live.plan(repo).line):
        return {}
    ref = parity.REMOTE + line if line.startswith(live.REMOTE) else "refs/heads/" + line
    main = parity.read(repo, "rev-list", "--first-parent", ref, "--").decode().split()
    if not main:
        return {}
    distance = {oid: i for i, oid in enumerate(main)}
    copies = Counter(w.place for w in votes)
    orders = Counter(r.id for r in (*reads.readings, *reads.retained))
    active = {r.id: r for r in reads.readings}
    leads = {r.id: r.lead for r in (*reads.readings, *reads.retained)}
    world = reads.world
    disputed = {actor for actor, claim in who_hears.disputes(world).items() if not claim.chosen}
    unavailable = set(world.lost).union(expired or ())
    aliases = {world.now(actor) for actor in (*world.moves, *world.moved, *disputed) if actor[0] in unavailable or actor in disputed}
    incomplete = set[who_read.Word]()
    assigned = dict[str, who_read.Word]()
    for w in votes:
        if not (a := w.order) or a.repo != main[-1] or copies[w.place] != 1 or a.replacement == "invalid":
            continue
        assigned[a.id] = w
        if (
            orders[a.id] != 1
            or (r := active.get(a.id))
            and (
                (r.writer, r.repo, r.unit, r.reader, r.state, r.at) != (a.writer, a.repo, a.unit, w.who, a.state, a.at)
                or r.ended - r.when != a.completed - a.at
                or world.now(r.lead) != world.now(a.lead)
                or r.model.replace("/", " ", 1) != w.model
                or w.ids[0] != (f"{r.base}..{r.tip}" if r.base else r.tip)
            )
        ):
            incomplete.add(w)
            continue
        people = {a.writer, a.lead, w.who, leads[a.id]}
        people.update({world.now(actor) for actor in people})
        if any(
            not all(actor) or actor[0] in unavailable or actor in aliases or actor in disputed or actor in world.moves and world.now(actor) == actor
            for actor in people
        ):
            incomplete.add(w)
    refused = {key: w for key, w in assigned.items() if w in refusals}
    replies = {go for no, go in answered if no in refused}
    ranges = {
        w: (low, tip)
        for key, w in assigned.items()
        if key in refused or key in replies
        for low, _, tip in [w.ids[0].partition("..")]
        if low in distance and tip not in distance and re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", tip)
    }
    if not ranges:
        return {}
    oldest = max(distance[low] for low, _ in ranges.values())
    graph = parity.outside(repo, {main[0], *(tip for _, tip in ranges.values())}, [main[oldest]])
    refused_tips = {tip for w, (_, tip) in ranges.items() if not w.yes}
    linear_forks = dict[str, str]()
    last_refusal = dict[str, str]()
    for oid, parents in reversed(graph.items()):
        if oid in distance:
            linear_forks[oid] = oid
        elif len(parents) == 1:
            parent = parents[0]
            linear_forks[oid] = linear_forks.get(parent, "")
            last_refusal[oid] = parent if parent in refused_tips else last_refusal.get(parent, "")
    returns = {
        go
        for key, go in answered
        if key in refused and (no := refused[key].order) and go in assigned and (reply := assigned[go].order)
        if (no.writer, no.unit, no.tip) == (reply.writer, reply.unit, last_refusal.get(reply.tip))
    }
    bounds = dict[who_read.Word, tuple[int, int]]()
    narrowed = dict[who_read.Word, who_read.Word]()
    for w, (low, tip) in ranges.items():
        fork = linear_forks.get(tip)
        if not fork or distance[fork] >= distance[low]:
            continue
        if w.yes and (not w.order or w.order.id not in returns):
            continue
        bounds[w] = distance[fork], distance[low]
        narrowed[w] = w._replace(ids=(f"{fork}..{tip}", *w.ids[1:]))
    if not refusals.intersection(narrowed):
        return {}
    first_join = distance.copy()
    for oid, parents in graph.items():
        if oid in first_join:
            for parent in parents:
                first_join[parent] = max(first_join.get(parent, -1), first_join[oid])
    visible = {(w, first_join[oid]) for oid, one in found.items() if oid in first_join for w in one.words if w.yes}
    published = set[str]()
    if incomplete:
        for key, go in readings.Known(world).with_history(votes).answered() - answered:
            if key in assigned and assigned.get(go) in incomplete:
                incomplete.add(assigned[key])
    for key, go in answered:
        if key not in assigned:
            continue
        if go not in assigned or assigned[go] in incomplete:
            incomplete.add(assigned[key])
            continue
        no, reply = assigned[key].order, assigned[go].order
        if not no or not reply or assigned[key] in incomplete or (no.writer, no.unit) != (reply.writer, reply.unit):
            continue
        if reply.tip not in first_join or (assigned[go], first_join[reply.tip]) not in visible or assigned[key] in narrowed:
            continue
        if first_join[reply.tip] == first_join.get(no.tip) and graph.get(reply.tip) == [no.tip]:
            published.add(reply.tip)
    subjects = [*found, *sorted(published - found.keys())]
    separate = who_read.answers(state, repo, subjects, below, [narrowed.get(w, w) for w in votes], None, answered=answered, cache_patches=False)
    context = dict[str, tuple[who_read.Answer, list[who_read.Word]]]()
    ambiguous = {go for no, go in answered if refused.get(no) in narrowed and go not in returns}
    independent = {w for key, w in assigned.items() if key not in ambiguous and w not in narrowed}
    for oid, one in found.items():
        previous = separate[oid]
        if one.state not in (who_read.LOOK, who_read.YES) or oid not in first_join or not independent.issuperset(previous.words):
            continue
        overlap = [w for w in one.words if w in bounds and bounds[w][0] <= first_join[oid] < bounds[w][1] and (not w.yes or oid in distance)]
        if not refusals.intersection(overlap) or not set(one.words) <= set(previous.words).union(overlap):
            continue
        if previous.state == who_read.LOOK:
            context[oid] = previous._replace(words=[*previous.words, *overlap]), []
        elif previous.state == who_read.YES and (since := previous.since) and since in independent and since.order and since.order.tip in first_join:
            if any(w.order and w.order.writer == since.order.writer and w.unit == since.unit for w in overlap):
                continue
            evidence = [*overlap, *previous.words]
            if expired is None or since in incomplete or incomplete.intersection(evidence):
                reason = "Some review evidence is unavailable. Check the original approval and the later review."
                context[oid] = previous._replace(state=who_read.LOOK, how=reason, words=evidence, since=None), []
            else:
                context[oid] = previous, overlap
    return context


def _who_read(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    if not opts.commits:
        raise desk.No("no_commit", "Name the commits, or a range: `harness desk who-read BASE..TIP`.")
    repo = Path.cwd()
    try:
        commits, below = who_read.asked(repo, opts.commits)
    except HarnessError as exc:
        raise desk.No(exc.code, f"Git doesn't know all of that in {repo}. Stand in the repository, and fetch what is missing.") from None
    if not commits:
        raise desk.No("no_commit", "Nothing lies between these two. The older one stands first: BASE..TIP.")
    words_, silent = who_read.heard(state, now)
    missing = [f"{one.name}: {one.why}" for one in silent]
    reads = readings.known(state, desk.world(state, mine[0]), now, commits)
    votes = who_read.with_verdicts(words_, reads)
    reads = reads.with_history(words_)
    answered = reads.answered()
    found = who_read.answers(state, repo, commits, below, votes, now, answered=answered, cache_patches=False)
    context = dict[str, tuple[who_read.Answer, list[who_read.Word]]]()
    expired: set[str] | None = None
    if not reads.world.trouble and not reads.world.unread:
        if not silent:
            expired = set()
        elif all(one.machine and one.machine != mine[0] and not one.itself for one in silent):
            with suppress(*readings.broken()), neighbours.opened(state) as db:
                if db:
                    heard = dict(db.execute("SELECT id, heard FROM machines"))
                    if all(0 < heard.get(one.machine, 0) < now - who_read.LATE_S for one in silent):
                        expired = {one.machine for one in silent}
    with suppress(*readings.broken()):
        context = _range_context(state, repo, below, votes, reads, answered, found, expired)
    here = neighbours.name_here(state) or "this machine"

    def told(w: who_read.Word) -> Row:
        provider, _, model = w.model.rpartition(" ")
        said = {"piece": w.unit, "yes": w.yes, "commits": w.ids, "at": w.at, "thread": w.who[1]}
        return {**said, "machine": w.machine or here, "provider": provider, "model": model, "where": w.place, "line": w.line}

    rows: list[Row] = [
        {
            "commit": c,
            "title": one.title,
            "state": "unknown" if one.state == who_read.NOBODY and missing else one.state,
            "how": one.how,
            "words": [*map(told, one.words)],
            **({"range_context": [*map(told, overlap)]} if overlap else {}),
        }
        for c, raw in found.items()
        for one, overlap in [context.get(c, (raw, []))]
    ]
    of = Counter(row["state"] for row in rows)
    called = {"yes": "read, with a yes", "no": "with a no", "look": "a person looks", "nobody": "read by nobody", "unknown": "not known"}
    out = [f"{len(rows)} commits: " + ", ".join(f"{of[x]} {said}" for x, said in called.items() if of[x]) + "."]
    later = Counter(w for prior, overlap in context.values() for w in overlap if prior.since and prior.since.at > w.at)
    for word, count in Counter(w for _, overlap in context.values() for w in overlap).items():
        vote = "approval" if word.yes else "refusal"
        when = f" {later[word]} received approval after that {vote}." if later[word] else ""
        commits_read = "commit" if count == 1 else "commits"
        out.append(f"The {vote} in {word.place} for {word.unit} ({word.ids[0]}) includes {count} separately approved {commits_read}.{when}")
    for row in (row for row in rows if row["state"] != "yes"):
        out.append(f"{called[row['state']]}: {row['commit'][:10]} {row['title'][:90]}")
        for w in row["words"][:2]:
            who = " ".join(filter(None, (w["provider"], w["model"], "on", w["machine"])))
            where = f"{w['where']}:{w['line']}" if w["where"].startswith("/") else f"a message of {w['thread']}"
            out.append(f"    {'yes' if w['yes'] else 'no'}, {who_read.clock(w['at'])}, {w['piece'] or 'without a name'}: {where} ({who})")
        if row["how"]:
            out.append(f"    {row['how']}")
    if missing:
        out += ["What was said there may be missing here, also a no:", *(f"    {one}" for one in missing)]
    return {"ok": of["yes"] == len(rows), "commits": rows, "missing": missing}, out


def _units(given: Collection[str]) -> list[str]:
    return [desk.clean(unit, "the unit", 60) for unit in given]


def _unit_leads(state: Path, mine: Address, units: Collection[str], *, resume: bool = False) -> dict[str, set[Address]]:
    if not units:
        return {}
    world = desk.world(state, mine[0])
    repos = set(world.repos.get(mine, ()))
    leads = {unit: set[Address]() for unit in units}
    for one in (*world.newest.values(), *world.asks):
        if one.unit not in leads:
            continue
        if isinstance(one, desk.Line):
            if one.note or world.dealt(one) and not world.dropped(one):
                continue
        elif one.kind not in desk.KINDS or one.route == desk.ONCE or not (world.open(one) or world.dropped(one)):
            continue
        lead = world.now(one.lead) if one.lead[1] else who_hears.leads(world, one.sender)
        if not lead:
            continue
        if lead != mine and repos and (other := world.repos.get(lead)) and repos.isdisjoint(other):
            continue
        leads[one.unit].add(lead)
    for unit, owners in leads.items():
        affected = {lead for lead in owners if lead == mine or resume and (not mine[1] or who_hears.over(world, mine, lead))}
        if owners and not affected:
            raise desk.No("reading_not_yours", f"{unit} is on another desk. Nothing changed. Ask the captain responsible for that unit.")
        leads[unit] = affected or {mine}
    return leads


def _plan(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    units, named = _units(opts.unit), ", ".join(opts.unit) or "all your units"
    if opts.successor:
        from harness_core import review_successor

        if len(units) != 1 or not opts.reader:
            raise desk.No("reading_successor", "Name one unit and its independent reviewer.")
        review_successor.appoint(state, mine, units[0], readings.target(opts.reader), *opts.successor, now=now)
        desk.spread(state, now)
        return {"ok": True, "tip": opts.successor[2]}, [f"One successor review appointed for {named} at {opts.successor[2]}. The FIX still stands."]
    out: list[str] = []
    if opts.reader or opts.joined or opts.nobody:
        target = readings.target(opts.reader) if opts.reader else {}
        joined = desk.clean(opts.joined, "the unit", 60) if opts.joined else ""
        if joined in units:
            raise desk.No("reading_joined", f"{joined} can't be read together with itself. Name the others with --unit.")
        if joined and not units:
            raise desk.No("reading_joined", f"Say with --unit which units are read together with {joined}.")
        _unit_leads(state, mine, [*units, joined] if joined else units)
        readings.planned(state, mine, units, target, joined, now)
        desk.spread(state, now)
        if target:
            out.append(f"{_who(target)} reads {named}. One begins by itself for whoever says `--ready`.")
        elif joined:
            out.append(f"{named}: read together with {joined}. The one reader begins by itself for whoever says `--ready` for {joined}.")
        else:
            out.append(f"Nobody has to read {named}.")
    its = readings.known(state, desk.world(state, mine[0]), now)
    if opts.reader:
        out += _waiting(its, mine, units)
    plans = [one for one in its.plans if its.world.now(one.lead) == mine]
    if not out:
        for one in sorted(plans, key=lambda one: one.unit):
            how = f"read with {one.joined}" if one.joined else _who(one.target) or "nobody has to read it"
            out.append(f"{one.unit or 'All others'}: {how}")
    rows = [dict(lead=one.lead, unit=one.unit, target=one.target, joined=one.joined, when=one.when) for one in plans]
    return {"ok": True, "plans": rows}, out or [_DEFAULT]


def _waiting(its: readings.Known, lead: Address, units: Collection[str]) -> list[str]:
    ready = [x for x in its.world.of(lead)[0] if x.ready and x.tip and not its.of(x.tip)]
    ready = [x for x in ready if not units or x.unit in units]
    return [
        f"{x.unit} is ready already. Its reader begins by itself within a minute or two." for x in ready if (plan := its.plan(lead, x.unit)) and plan.target
    ]


def _who(target: Row) -> str:
    if not target:
        return ""
    if target == readings.ANY:
        return "whoever can begin now"
    options = " ".join(str(value) for value in target.get("options", {}).values())
    return f"{target['providerInstanceId']}/{target['model']} {options}".strip()


def _dropped(before: desk.World | None, its: readings.Known, mine: Address, units: Collection[str], now: float) -> Said:
    world = its.world
    seen = {stop.unit for stop in its.stops if stop.who == mine and stop.stops and stop.when == now}
    effects = {unit: dict[str, str]() for unit in units}
    writers: set[tuple[Address, str]] = set()
    uncertain = "Could not confirm the current effect."

    def incomplete(view: desk.World, machine: str) -> bool:
        return bool(
            view.trouble or machine in view.lost or machine in view.unread or machine in view.unseen or view.machines.get(machine, machine != view.here)
        )

    for one in (*world.newest.values(), *world.asks):
        if one.unit not in effects:
            continue
        result = effects[one.unit]
        lead = world.now(one.lead) if one.lead[1] else who_hears.leads(world, one.sender)
        machines = one.sender[0], (lead or one.sender)[0]
        if isinstance(one, desk.Ask):
            active = world.open(one)
            closed = one.over or world.mark(one.id).over >= one.at
        else:
            active = not world.dealt(one)
            closed = world.mark(one.key).over >= one.at
        if one.unit not in seen or any(incomplete(world, m) for m in machines):
            result["unconfirmed"] = uncertain
        elif active:
            title = world.titles.get(lead, ("",))[0] if lead else ""
            result["still_open"] = f'Still open with "{threads.one_line(title, 80)}".' if title else "Still open."
        elif closed:
            result["closed"] = "Already closed."
        elif before is None or any(incomplete(before, m) for m in machines):
            result["unconfirmed"] = uncertain
        elif before.dropped(one) and world.dropped(one):
            result["already_stopped"] = "Already stopped."
        elif world.dropped(one) == now:
            result["dropped"] = "Dropped now."
            writers.add((world.now(one.sender), one.unit))
        else:
            result["unconfirmed"] = uncertain
    out = ["Stop saved for matching reviews."]
    for name, result in effects.items():
        if len(result) > 1:
            result.pop("closed", None)
        if "dropped" in result and len(result) > 1:
            result["dropped"] = "Part of the work was dropped."
        if not result:
            if name not in seen or world.trouble or world.blind or world.lost or world.unread or world.unseen or world.listed_before_silence:
                result["unconfirmed"] = uncertain
            else:
                result["no_match"] = "No matching desk entry. The stop applies to future reviews."
        out.append(f"{name} — {' '.join(result.values())}")
    if writers:
        out.append("`harness desk go-on NAME` lifts your stop.")
    for who, name in sorted(writers):
        if effects[name].keys() == {"dropped"} and world.states.get(who) in desk.WORKS:
            out.append(f"The writer of {name} is at work and doesn't hear this by itself: {desk.message(world, who, f'{name} is dropped. Stop there.')}")
    return {"saved": True, "effects": effects}, out


def _word(opts: argparse.Namespace, state: Path, mine: Address, now: float, stops: bool) -> Said:
    units = _units(opts.units)
    leads = {} if stops else _unit_leads(state, mine, units, resume=True)
    before = None
    if stops and units:
        with suppress(*readings.broken()):
            before = desk.world(state, mine[0], wait=0)
    readings.says(state, mine, units, stops, now)
    try:
        its = readings.known(state, desk.world(state, mine[0]), now)
    except readings.broken():
        if not stops or not units:
            raise
        message = f"Stop saved for {', '.join(units)}. Could not confirm the current effect."
        effects = {unit: {"unconfirmed": "Could not confirm the current effect."} for unit in units}
        return {"ok": False, "code": "desk_unavailable", "message": message, "saved": True, "units": units, "effects": effects}, [message]
    still = {unit for unit, owners in leads.items() if any(its.stopped(lead, unit) for lead in owners)}
    resumed = [unit for unit in units if unit not in still]
    answered = [] if stops or units and not resumed else _answered(state, its, mine, resumed, now)
    desk.spread(state, now)
    whose = "" if mine[1] else ", whoever leads it"
    named = ", ".join(units) or ("every unit" if whose else "all your units")
    if not stops:
        if not units and its.stopped(mine, ""):
            still.add("all of it")
        out: list[str] = []
        if resumed or not still:
            out.append(f"Readers may begin again for {', '.join(resumed) or named}{whose}, with {readings.ROUNDS} new rounds.")
        out += answered
        if not units and (left := its.dropped_by(mine)):
            out.append(f"Still dropped: {', '.join(left)}. `harness desk go-on NAME` takes that back.")
        if still:
            out.append(f"Still stopped: {', '.join(sorted(still))}. Only whoever set each remaining stop can lift it.")
        return {"ok": not still, "units": units, "stopped": bool(still)}, out
    receipt: Row = {}
    out = [f"No reader begins any more for {named}{whose}. `harness desk go-on` lifts it."]
    if units:
        receipt, out = _dropped(before, its, mine, units, now)
    runs = [one for one in its.readings if one.state == readings.OPEN and one.began]
    runs = [one for one in runs if whose or its.world.now(one.lead) == mine or units and who_hears.over(its.world, mine, one.lead)]
    runs = [one for one in runs if not units or one.unit in units]
    if runs and whose:
        out.append("A reader that runs is ended in T3, by the thread that is called `reading` and its ID, or by its writer:")
    for one in runs:
        if one.reader[1].startswith(readings.OURS):
            out.append(f"{one.unit}: its reader, reading {one.id}, ends by itself in a minute.")
            continue
        to = its.world.now(one.writer)
        said = f"{one.unit}: its reader, reading {one.id}, has run for {neighbours.since(now - one.when)}. Among agents only its writer can end it"
        if held := desk.held(its.world, to):
            out.append(f"{said}, who {held}")
        elif desk.state_of(its.world, to) in desk.WORKS:
            out.append(f"{said}, who reads that at the next step.")
        else:
            wakes = desk.message(its.world, to, f"The reading of {one.unit} was stopped. End its reader.")
            out.append(f"{said}, who rests. This wakes them: {wakes}")
    return {"ok": True, "units": units, "running": [one.id for one in runs], **receipt}, out


def _answered(state: Path, its: readings.Known, lead: Address, units: Collection[str], now: float) -> list[str]:
    out = list[str]()
    for ask in its.world.of(lead)[1] if lead[1] else ():
        about = ask.kind == desk.STUCK and ask.text.startswith(readings.STOOD)
        if about and (ask.unit in units or not units):
            said = f"Go on, with new rounds. What you have handed in gets its reader by itself. After a repair hand in the new commit with `harness desk say --ready --unit {shlex.quote(ask.unit)}`."
            try:
                desk.answer(state, its.world, lead, desk.answer_reference(ask), said, now)
            except desk.No as exc:
                if exc.code != "desk_answer_pending":
                    raise
                out.append(exc.said)
                continue
            if desk.state_of(its.world, its.world.now(ask.sender)) not in desk.WORKS:
                out.append(desk.answer_comes(its.world, ask, said))
    return out


def _stop(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    return _word(opts, state, mine, now, True)


def _go_on(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    return _word(opts, state, mine, now, False)


def _changed(repo: Path, start: str, tip: str) -> list[str]:
    raw = parity.read(repo, "diff", "--name-only", "--no-renames", "-z", start, tip)
    return [os.fsdecode(one) for one in raw.split(b"\0") if one]


def looked(state: Path, mine: Address, unit: str, line: Mapping[str, str], now: float) -> Said:
    zone = words.zone()
    at = promised.seen_at(line["seen"], now, zone) if line["tip"] else None
    with suppress(*readings.broken()):
        repo = Path(parity.read(Path.cwd(), "rev-parse", "--show-toplevel").decode().rstrip("\n"))
        begin = own_changes.since(repo, line["branch"], line["tip"]) if at else None
        names = _changed(repo, begin.commit, line["tip"]) if begin and begin.commit else []
        times = [((repo / one).lstat().st_mtime, one) for one in names if (repo / one).is_file()]
        last, name = max(times, default=(0.0, ""))
        if at and last >= at + 60:
            both = [datetime.fromtimestamp(one, zone) for one in (at, last)]
            form = "%H:%M" if both[0].date() == both[1].date() else "%d %b %H:%M"
            hint = [
                f"What you saw is from {both[0]:{form}}, and `{threads.one_line(name)}` was changed at {both[1]:{form}}. Look once more with this commit, or say why it still holds."
            ]
            return {"looked": hint}, hint
    return {}, []


def _around(repo: Path, piece: Piece, last: Reading | None) -> tuple[Piece, list[list[object]], list[str]]:
    new = last and last.base == piece.base and last.tip in piece.older and not readings.anew(last)
    start = last.tip if new and last else piece.base
    names = _changed(repo, start, piece.tip)
    whole = _changed(repo, piece.base, piece.tip) if new else names
    there = [name for name in names if (repo / name).exists()]
    scan = WorkspaceScan()
    with workspace_policy.command_scope():
        policy = consult.load_policy(repo)
        rules = scan.for_agents(repo)
        if hits := scan.range_hits(Repository.at(repo), f"{piece.base}..{piece.tip}"):
            places = ", ".join(dict.fromkeys(f"{hit.path}:{hit.line}" for hit in hits[:5]))
            raise desk.No(
                "reading_leak",
                f"No reader begins, because something in it may not leave this machine: {places}. `harness leak scan --range {piece.base[:12]}..{piece.tip[:12]}` says what.",
            )
        found = consult.gather_review_context(repo, there, ruleset=rules, max_doc_chars=0)
        fits = consult.paths_allowed(repo, policy, whole)
        models: list[list[object]] = [
            [
                x.providerInstanceId,
                x.model,
                x.line.lower(),
                fits(x),
                x.effort,
                x.options,
            ]
            for x in policy.allowed_models
        ]
    risky = consult.match_high_risk_paths(names, policy)
    around = (
        (
            f"{len(names)} files changed{' since the last reading' if new else ''}",
            names,
        ),
        ("Of these the most critical", risky),
        ("Read first how the repository is built", [found["primary_architecture_doc"]]),
        ("Files that name what was changed", found["callers"]),
        ("Tests that belong to it", found["mapped_tests"]),
        ("On the ways through the program it is", _ways(repo, start, piece.tip)),
    )
    context = tuple((what, _few(names_)) for what, names_ in around)
    return piece._replace(around=context), models, whole


def _ways(repo: Path, start: str, tip: str) -> list[str]:
    try:
        places = [f"{one.path}:{one.name}" for one in reach.changed(repo, start, tip).places.values()]
    except HarnessError:
        return []
    return [one.said for one in ways_found.lie_on(repo, places)]


def _few(names: Sequence[str]) -> tuple[str, ...]:
    clean = [threads.one_line(name, 200) for name in names[:NAMES] if name]
    return (*clean, *([f"and {len(names) - NAMES} more"] if len(names) > NAMES else []))


def _alone(thread: str, repo: Path) -> bool:
    try:
        own = threads.own_worktree(thread)
    except neighbours.broken():
        return False
    return own is not None and repo.resolve().is_relative_to(own[0])


_SCREENS: Final = tuple(".tsx .jsx .vue .svelte .astro .css .scss .html".split())
_MOCKUP: Final = re.compile(
    r"\bmock[ -]?ups?\b|\b(?:like|match|approved|design)\b[^\n]*?(?:https?://|\.(?:png|jpe?g|webp)\b)",
    re.I,
)
_ATTACH: Final = "harness ui attach --route {} --image {} --spec-image {}"
_EXAMPLE: Final = _ATTACH.format("ROUTE", "SCREEN.png", "MOCKUP.png")


def _picture_sets(piece: Piece, folder: Path, captures: Sequence[Row], required: Collection[str]) -> tuple[Piece, str]:
    labels = {"spec": "Approved mockup", "fold": "Current screen", "before": "Before", "compare": "Comparison"}
    pictures: list[tuple[str, tuple[str, ...]]] = []
    missing: list[str] = []
    for number, capture in enumerate(captures, 1):
        route, size = capture["route"], capture["viewport"]
        where = f"{number}. {screen.name(route)} ({screen.name(size)})"
        shots = {
            s["kind"]: s["path"] for s in capture["screenshots"] if s["viewport"] == size and (p := Path(s["path"])).resolve().parent == folder and p.is_file()
        }
        expected = {"fold", *(s["kind"] for s in capture["screenshots"])}
        if route in required:
            expected.add("spec")
        missing.extend(f"{where} {label.lower()}" for kind, label in labels.items() if kind in expected and kind not in shots)
        if "fold" not in shots or ("spec" in expected and "spec" not in shots):
            continue
        for kind, label in labels.items():
            if kind in shots:
                new = " (nothing before)" if kind == "fold" and capture.get("before") == ui_proof.NOTHING else ""
                pictures.append((f"{where} {label} on the writer’s machine{new}", (shots[kind],)))
    warning = ""
    if missing:
        warning = f"Missing for this commit: {', '.join(missing)}. Run `harness ui attach` again with all pictures in one call."
    return piece._replace(around=piece.around + tuple(pictures)), warning


def _pictures(piece: Piece, thread: str, changed: Sequence[str]) -> tuple[Piece, str]:
    if not any(name.endswith(_SCREENS) for name in changed):
        return piece, ""
    if not _MOCKUP.search(piece.asked):
        order = None
        with suppress(*readings.broken()):
            order = threads.came(thread, "")
        if not order or not _MOCKUP.search(order.first_text):
            return piece, ""
    route, shots = "ROUTE", dict[str, str]()
    try:
        repo = piece.folder
        ws, config = radar.resolve_workspace(repo), paths.resolve()
        tree = receipts.git_tree_sha_for_commit(repo, piece.tip)
        key = receipts.canonical_repo_key(repo, ws)
        proof = tree and receipts.latest_visual_receipt(config, ws, repo=key, tree_sha=tree)
        if problem := ui_proof.visual_input_problem(config, ws, key, proof or None, repo=repo, changed=changed):
            return piece, problem
        if proof and proof["captures"]:
            folder = receipts.visual_proof_dir(config, ws) / proof["visual_id"]
            captures = proof["captures"]
            if len(captures) > 1 and any(s["kind"] == "spec" for c in captures for s in c["screenshots"]):
                return _picture_sets(piece, folder, captures, ui_proof.load_ui_policy(ws).route_specs_map())
            capture = captures[0]
            route = capture["route"]
            shots = {s["kind"]: s["path"] for s in capture["screenshots"] if (p := Path(s["path"])).resolve().parent == folder and p.is_file()}
    except readings.broken():
        return piece, f"Could not read this commit’s pictures. Use `{_EXAMPLE}`."
    image, spec = shots.get("fold"), shots.get("spec")
    if image and spec:
        pair = (
            ("Approved mockup on the writer’s machine", (spec,)),
            ("Current screen on the writer’s machine", (image,)),
        )
        return piece._replace(around=piece.around + pair), ""
    missing = "mockup" if image else "screen" if spec else "screen and mockup"
    command = screen.command(_ATTACH, route, image or "SCREEN.png", spec or "MOCKUP.png")
    return piece, f"Missing {missing} for this commit. Use `{command or _EXAMPLE}`."


def ready(state: Path, mine: Address, unit: str, line: Mapping[str, str], now: float, *, again: ready_hand.Attempt | None = None) -> Said:
    if not again:
        readings.look(state, mine, now)
    its = readings.known(state, desk.world(state, mine[0]), now)
    mine_ = [one for one in its.world.lines if one.sender == mine and one.unit == unit]
    if not line["tip"] or not mine_:
        return {"why": "no commit"}, ["There is no commit here, so there is nothing to read."]
    lead = its.world.now(mine_[-1].lead)
    repo = Path(parity.read(Path.cwd(), "rev-parse", "--show-toplevel").decode().rstrip("\n"))
    base, open_, first = own_changes.began(repo, line["branch"], line["tip"])
    if base and (prior := its.of(base)) and prior.unit == unit and prior.base and running.taken_back(repo, base, running.of(state, repo).line):
        base = prior.base
        open_.update(parity.outside(repo, [prior.tip], [base]))
    called = own_changes.identity(repo)
    before = any(one.tip == line["tip"] and its.world.now(one.sender) != its.world.now(mine) for one in its.world.lines)
    own = first and not before and 0 < threads.born(mine[1]) <= first and _alone(mine[1], repo)
    if not again:
        desk.made(state, mine_[-1], called if open_ else "", bool(own), now)
    older = open_ - {line["tip"]}
    if open_ and not base:
        return {"why": "alone"}, ["Nothing of this repository is published, so nobody can say where this piece begins. No reader begins."]
    if not base:
        return {"why": "published"}, ["This commit is published already, so no reader begins."]
    piece = Piece(
        repo,
        called,
        line["tip"],
        base,
        frozenset(older),
        line["text"],
        line["unchecked"],
        line["file"],
        asked=line.get("asked", ""),
        seen=line.get("seen", ""),
        different=line.get("different", ""),
    )
    its = readings.known(state, its.world, now, {line["tip"], *older})

    step = readings.next_step(its, mine, lead, unit, piece)
    theirs = step.reading and step.reading.state == readings.OPEN and readings.shared(its, step.reading, mine)
    if step.reading and not theirs:
        return {"id": step.reading.id, "state": step.reading.state}, [step.why]
    mends: dict[str, list[str]] = {}
    integration: Row = {}
    needed, merged = landing.to_read(state, its, piece, mends=mends, integration=integration) if not step.reading else (None, set[str]())
    if needed == {}:
        return {"why": "covered"}, ["Everything that needs a reader already has its yes."]
    barred = bool(step.why and not step.unnamed and not theirs)
    read = readings.read_before(its, mine, lead, unit, piece)
    try:
        last = next((one for one in reversed(read) if one.state != readings.OPEN), None)
        piece, models, changed = _around(repo, piece, last)
    except desk.No:
        if barred:
            return {"why": step.why}, [step.why]
        raise
    if needed and len(needed) == 1 and (files := needed.get(piece.tip)):
        if integration:
            scope = f"Review the whole integration and check the resolution with `git show --remerge-diff {piece.tip}`"
            piece = piece._replace(around=((scope, files), *piece.around))
        else:
            piece = piece._replace(around=((f"Read only the merge resolution with `git show --remerge-diff {piece.tip}`", files),))
    piece, missing = _pictures(piece, mine[1], changed)
    unread = own_changes.unread(repo, base, piece.tip, [(one.base, one.tip) for one in read])
    piece = piece._replace(
        unread={tip: new and [oid for oid in new if oid in open_] for tip, new in unread.items()}, mends=mends if needed is not None else None
    )
    at = again.at if again else now
    about = fresh_readers.details(mine, piece, models, at, mine_[-1].ticket, merged, integration)
    eligible = bool(own and not (integration or theirs or merged or barred or step.reading))
    attempt = ready_hand.prepare(state, mine, lead, unit, now, about, again, eligible)
    fresh_readers.keeps(
        state,
        mine,
        lead,
        unit,
        piece,
        models,
        at,
        mine_[-1].ticket,
        merged,
        integration=integration,
        shared=step.reading if theirs else None,
        attempt=attempt,
        again=bool(again),
    )
    if again:
        return {"why": "restored", "at": at}, ["The original hand-in is complete. Its existing review requirements still apply."]

    def reply(info: Row, lines: list[str]) -> Said:
        if missing:
            info["pictures"] = missing
            lines.insert(0, missing)
        return info, lines

    if theirs and step.reading:
        return reply({"id": step.reading.id, "state": step.reading.state}, [step.why])
    if barred:
        return reply({"why": step.why}, [step.why])
    if silent := fresh_readers.silent(its.world, lead, now):
        return reply({"why": "silent"}, [silent])
    desk.spread(state, now)
    why, _ = readings.still_at(its, mine, lead, unit, piece, now)
    when = f"{why[0].upper()}{why[1:]}" if why else step.why or "The harness will ask a reader within a minute"
    out = [f"{when}. Its verdict comes to you, and there is nothing to send. Go on with what is next, or end your turn."]
    if edits := sum(state_ != "??" for _, state_ in parity.dirty_entries(repo)):
        out.insert(0, f"{edits} changed files here are not in this commit, so the reader won't see them.")
    return reply({"why": "begins", "reader": True}, out)


def answer(state: Path, mine: Address, unit: str, line: Mapping[str, str], now: float) -> Said:
    try:
        found, out = ready(state, mine, unit, line, now)
    except desk.No as exc:
        if exc.code in ("ready_unconfirmed", "ready_changed", "ready_missing", "ready_checkout"):
            raise
        found, out = {"why": exc.code}, [exc.said]
    except readings.broken() as exc:
        name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        found, out = {"why": name}, [f"No reader can be asked for right now ({name}). Your line lies on the desk all the same. Say it once more in a minute."]
    return {"reading": found}, out


def _reservation(config: paths.HarnessPaths, tip: str, now: float, as_json: bool) -> int:
    try:
        row = fresh_readers.reservation(config, desk.me(), tip, now)
    except readings.broken() as exc:
        message = exc.said if isinstance(exc, desk.No) else "Cannot verify the reservation. Ask your captain before retrying."
        print(json.dumps(dict(ok=False, state="error", message=message)) if as_json else message)
        return 1
    unit = row["unit"]
    withdraw = f"Do not land {tip}." if len(tip) == 40 else f"I withdraw {unit}."
    message = {
        "started": "A start or order is recorded. Follow that review. Do not withdraw or resubmit to restart it.",
        "retiring": "Cleanup is pending. Wait for confirmed retirement. If delivery is uncertain, ask your captain. Do not resubmit.",
        "held": "Check the assignment, holds and review plan with your captain. Do not retry.",
        "review-only": "This order needs both the issuing captain’s confirmation and the project lead’s instruction. Publication remains on hold. Do not resubmit.",
        "ended": "The local request ended. This does not confirm remote delivery or retirement. Ask your captain before retrying.",
        "unknown": "A previous delivery cannot be ruled out. Ask your captain to check the receiving machine. Do not withdraw or resubmit.",
        "blocked": (
            "The receiver still shows the original completed review and no delivery record for this order. "
            "Confirm the same checkout, assignment, plan, scope and review history with your captain. "
            "If a start or delivery is possible, stop here. Otherwise withdraw once with "
            f"`harness desk say --unit {shlex.quote(unit)} {shlex.quote(withdraw)}` and repeat this check until retired."
        ),
        "retired": (
            "With your captain’s confirmation that the request is unchanged and no start is possible, "
            "verify this commit again and repeat the original `harness desk say --ready` once with fresh evidence. "
            "Wait for a new approval on this commit."
        ),
    }.get(row["state"], "Wait for the scheduler. Do not submit a second request.")
    if as_json:
        print(json.dumps({**row, "message": message}))
    else:
        print(f"{unit} {tip} — {row['state']}")
        if row["order"]:
            print(f"Order {row['order']} for {row['reader']} on {row['machine']}")
        if row["why"]:
            print(row["why"])
        print(message)
    return 0


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="harness readings",
        allow_abbrev=False,
        description="How long the hand-ins of all machines waited until a reader looked at them, what they waited for, and which wait now.",
    )
    view = parser.add_mutually_exclusive_group()
    view.add_argument("--days", type=int, default=7, metavar="N", help="these days against the same number before them")
    view.add_argument("--reservation", metavar="COMMIT", help="check this thread’s review order and cleanup for the full commit without changing it")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days begins at 1")
    config, now = paths.resolve(), time.time()
    if args.reservation is not None:
        return _reservation(config, args.reservation, now, args.json)
    since = now - args.days * 86_400
    waits, missing = _everywhere(config, 2 * since - now, now)
    parts = [[one for one in waits if one.at > since], [one for one in waits if one.at <= since]]
    this, before = (fresh_readers.counted(part, now) for part in parts)
    open_ = [one for one in parts[0] if not one.began and not one.over]
    out = [_counts(f"The last {args.days} days", this), _counts("As many days before", before)]
    if this["causes"]:
        out.append("What they waited for: " + ", ".join(f"{fresh_readers.CAUSES.get(code, code)} ({n})" for code, n in this["causes"].items()) + ".")
    try:
        past = [one.how for one in older.past(config.state, desk.world(config.state, threads.machine()))]
    except readings.broken() as exc:
        past, missing = [], [*missing, f"the findings that are over, unread here: {threads.one_line(str(exc), 120)}"]
    none = past.count(older.NONE)
    ended = none + past.count(older.LIVE)
    out += [f"Of the last {ended} findings that are over, {none} were no fault."] if ended else []
    out += ["No reader is known of:"] if open_ else []
    out += [f"  {one.unit}, {one.tip[:12]}, for {neighbours.since(now - one.at)}{f': {one.why}' if one.why else ''}" for one in open_]
    out += ["Not in it:", *(f"  {one}" for one in missing)] if missing else []
    if args.json:
        out = [
            json.dumps(
                {
                    "ok": True,
                    "days": args.days,
                    "now": this,
                    "before": before,
                    "open": [one._asdict() for one in open_],
                    "missing": missing,
                    "findings": {"over": ended, "no_fault": none},
                }
            )
        ]
    print("\n".join(out))
    return 0


def _everywhere(config: paths.HarnessPaths, since: float, now: float) -> tuple[list[fresh_readers.Wait], list[str]]:
    ask: Row = {"do": "reader-waits", "since": since}
    with neighbours.opened(config.state) as db:
        heard = dict(db.execute("SELECT id, heard FROM machines")) if db else {}
    names = {id_: name for id_, name in kept_messages.places(config.state).items()}
    quiet = [name for id_, name in names.items() if now - heard.get(id_, 0) > neighbours.SILENT_S]
    missing = [f"{name}: not heard for a while" for name in quiet]

    def one(name: str) -> Row | str:
        try:
            return handed.there(config, name, ask)
        except HarnessError as exc:
            said = getattr(exc, "said", "") or exc.code
            return f"{name}: " + ("its harness is older and doesn't know this yet" if "(KeyError)" in said else threads.one_line(said, 120))

    with ThreadPoolExecutor(8) as pool:
        said = [*pool.map(one, ["", *(name for name in names.values() if name not in quiet)])]
    missing += [x for x in said if isinstance(x, str)]
    rows = [fresh_readers.Wait(*row) for x in said if not isinstance(x, str) for row in x["waits"]]
    return sorted(rows, key=lambda one: one.at), missing


def _counts(when: str, of: Row) -> str:
    if not of["hand_ins"]:
        return f"{when}: no hand-in is known."
    hours = f", {of['over_an_hour']} waited over an hour" if of["over_an_hour"] else ""
    away = f" {of['put_away']} were put away or replaced without a reader." if of["put_away"] else ""
    left = f" Of {of['unread']} no reader is known." if of["unread"] else ""
    return f"{when}: {of['hand_ins']} hand-ins, and a reader looked at {of['read']}. Half of them waited {of['half_min']} min at most, nine of ten {of['nine_of_ten_min']} min{hours}.{away}{left}"
