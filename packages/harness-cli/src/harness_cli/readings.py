"""The part of `harness desk` that brings a finished piece to its reader: the plan of the lead, the stop, and the one call that
"ready" is answered with. And `harness readings`: how long the hand-ins of all machines waited for somebody to look, and why."""

import argparse
import json
import os
import re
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
    files,
    fresh_readers,
    handed,
    kept_messages,
    neighbours,
    own_changes,
    parity,
    paths,
    places,
    promised,
    readings,
    t3_runs,
    threads,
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
ANYBODY: Final = ("stop", "go-on", "who-read")
"""These also work in a shell without a thread, so that a person can say them. A stop then counts for all."""


def add(sub: Any) -> Mapping[str, Any]:
    plan = sub.add_parser(
        "plan", allow_abbrev=False, help="as a lead: who reads what is ready"
    )
    how = plan.add_mutually_exclusive_group()
    how.add_argument("--reader", default="", metavar="TARGET", help="any, for whoever has room and has written none of it. Or as JSON, the target that T3's delegate_task takes")  # fmt: skip
    how.add_argument("--with", dest="joined", default="", metavar="UNIT", help="it is read together with this one")  # fmt: skip
    how.add_argument("--nobody", action="store_true", help="nobody has to read it")
    plan.add_argument("--unit", action="append", default=[], help="only for this one. Without it for all of yours")  # fmt: skip
    stop = sub.add_parser("stop", allow_abbrev=False, help="no reader begins any more")
    on = sub.add_parser("go-on", allow_abbrev=False, help="readers may begin again, with new rounds")  # fmt: skip
    for one in (stop, on):
        one.add_argument("units", nargs="*", metavar="UNIT", help="without a name: all")
    for one in (plan, stop, on):
        one.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    who = sub.add_parser("who-read", allow_abbrev=False, help="which of these commits have a reader's yes. End code 0 if all have one")  # fmt: skip
    who.add_argument("commits", nargs="*", metavar="COMMIT", help="or a range, BASE..TIP, in the repository where you stand")  # fmt: skip
    who.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"plan": _plan, "stop": _stop, "go-on": _go_on, "who-read": _who_read}


def _who_read(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    if not opts.commits:
        raise desk.No("no_commit", "Name the commits, or a range: `harness desk who-read BASE..TIP`.")  # fmt: skip
    repo = Path.cwd()
    try:
        commits, below = who_read.asked(repo, opts.commits)
    except HarnessError as exc:
        raise desk.No(exc.code, f"Git doesn't know all of that in {repo}. Stand in the repository, and fetch what is missing.") from None  # fmt: skip
    if not commits:
        raise desk.No("no_commit", "Nothing lies between these two. The older one stands first: BASE..TIP.")  # fmt: skip
    words_, missing = who_read.known(state, now)
    found = who_read.answers(state, repo, commits, below, words_, now)
    here = neighbours.name_here(state) or "this machine"

    def told(w: who_read.Word) -> Row:
        provider, _, model = w.model.rpartition(" ")
        said = {"piece": w.unit, "yes": w.yes, "commits": w.ids, "at": w.at, "thread": w.who[1]}  # fmt: skip
        return {**said, "machine": w.machine or here, "provider": provider, "model": model, "where": w.place, "line": w.line}  # fmt: skip

    rows: list[Row] = [{"commit": c, "title": one.title, "state": "unknown" if one.state == who_read.NOBODY and missing else one.state, "how": one.how, "words": [*map(told, one.words)]} for c, one in found.items()]  # fmt: skip
    of = Counter(row["state"] for row in rows)
    called = {"yes": "read, with a yes", "no": "with a no", "look": "a person looks", "nobody": "read by nobody", "unknown": "not known"}  # fmt: skip
    out = [f"{len(rows)} commits: " + ", ".join(f"{of[x]} {said}" for x, said in called.items() if of[x]) + "."]  # fmt: skip
    for row in (row for row in rows if row["state"] != "yes"):
        out.append(f"{called[row['state']]}: {row['commit'][:10]} {row['title'][:90]}")
        for w in row["words"][:2]:
            who = " ".join(filter(None, (w["provider"], w["model"], "on", w["machine"])))  # fmt: skip
            # The ID of a message is long and says nothing. Whoever wants to read it opens the thread.
            where = f"{w['where']}:{w['line']}" if w["where"].startswith("/") else f"a message of {w['thread']}"  # fmt: skip
            out.append(f"    {'yes' if w['yes'] else 'no'}, {who_read.clock(w['at'])}, {w['piece'] or 'without a name'}: {where} ({who})")  # fmt: skip
        if row["how"]:
            out.append(f"    {row['how']}")
    if missing:
        out += ["What was said there may be missing here, also a no:", *(f"    {one}" for one in missing)]  # fmt: skip
    return {"ok": of["yes"] == len(rows), "commits": rows, "missing": missing}, out


def _units(given: Collection[str]) -> list[str]:
    return [desk.clean(unit, "the unit", 60) for unit in given]


def _plan(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    units, named = _units(opts.unit), ", ".join(opts.unit) or "all your units"
    out: list[str] = []
    if opts.reader or opts.joined or opts.nobody:
        target = readings.target(opts.reader) if opts.reader else {}
        joined = desk.clean(opts.joined, "the unit", 60) if opts.joined else ""
        if joined in units:
            raise desk.No("reading_joined", f"{joined} can't be read together with itself. Name the others with --unit.")  # fmt: skip
        if joined and not units:
            raise desk.No("reading_joined", f"Say with --unit which units are read together with {joined}.")  # fmt: skip
        readings.planned(state, mine, units, target, joined, now)
        desk.spread(state, now)
        if target:
            out.append(f"{_who(target)} reads {named}. Whoever says `--ready` gets the call for it.")  # fmt: skip
            if not target.get("options") and target != readings.ANY:
                out.append("It has no effort option, so T3 takes its default, which is low.")  # fmt: skip
        elif joined:
            out.append(f"{named}: read together with {joined}. Whoever says `--ready` for {joined} gets the one call.")  # fmt: skip
        else:
            out.append(f"Nobody has to read {named}.")
    its = readings.known(state, desk.world(state, mine[0]), now)
    if opts.reader:
        out += _waiting(its, mine, units)
    plans = [one for one in its.plans if its.world.now(one.lead) == mine]
    if not out:
        for one in sorted(plans, key=lambda one: one.unit):
            how = f"read with {one.joined}" if one.joined else _who(one.target) or "nobody has to read it"  # fmt: skip
            out.append(f"{one.unit or 'All others'}: {how}")
    rows = [one._asdict() for one in plans]
    return {"ok": True, "plans": rows}, out or [
        "You have named no reader, so nothing that is ready is read by itself: harness desk plan --reader any"
    ]


def _waiting(its: readings.Known, lead: Address, units: Collection[str]) -> list[str]:  # fmt: skip
    """What was ready before somebody was named to read it. Its reader begins by itself, whether its writer works or rests."""
    ready = [x for x in its.world.of(lead)[0] if x.ready and x.tip and not its.of(x.tip)]  # fmt: skip
    ready = [x for x in ready if not units or x.unit in units]
    return [f"{x.unit} is ready already. Its reader begins by itself within a minute or two." for x in ready if (plan := its.plan(lead, x.unit)) and plan.target]  # fmt: skip


def _who(target: Row) -> str:
    if not target:
        return ""
    if target == readings.ANY:
        return "whoever has room"
    options = " ".join(str(value) for value in target.get("options", {}).values())
    return f"{target['providerInstanceId']}/{target['model']} {options}".strip()


def _word(opts: argparse.Namespace, state: Path, mine: Address, now: float, stops: bool) -> Said:  # fmt: skip
    units = _units(opts.units)
    readings.says(state, mine, units, stops, now)
    desk.spread(state, now)
    its = readings.known(state, desk.world(state, mine[0]), now)
    whose = "" if mine[1] else ", whoever leads it"
    named = ", ".join(units) or ("every unit" if whose else "all your units")
    if not stops:
        still = [unit or "all of it" for unit in units or [""] if its.stopped(mine, unit)]  # fmt: skip
        out = [f"Readers may begin again for {named}{whose}, with {readings.ROUNDS} new rounds."]  # fmt: skip
        out += _answered(state, its, mine, units, now)
        if still:
            out.append(f"But {', '.join(still)} was also stopped by somebody at a shell. Only they lift that.")  # fmt: skip
        return {"ok": True, "units": units, "stopped": bool(still)}, out
    out = [f"No reader begins any more for {named}{whose}. `harness desk go-on` lifts it."]  # fmt: skip
    runs = [one for one in its.readings if one.state == readings.OPEN and one.began]
    runs = [one for one in runs if whose or its.world.now(one.lead) == mine]
    runs = [one for one in runs if not units or one.unit in units]
    if runs and whose:
        out.append("A reader that runs is ended in T3, by the thread that is called `reading` and its ID, or by its writer:")  # fmt: skip
    for one in runs:
        if one.reader[1].startswith(readings.OURS):
            out.append(f"{one.unit}: its reader, reading {one.id}, ends by itself in a minute.")  # fmt: skip
            continue
        to = its.world.now(one.writer)
        said = f"{one.unit}: its reader, reading {one.id}, has run for {neighbours.since(now - one.when)}. Among agents only its writer can end it"  # fmt: skip
        if held := desk.held(its.world, to):
            out.append(f"{said}, who {held}")
        elif desk.state_of(its.world, to) in desk.WORKS:
            out.append(f"{said}, who reads that at the next step.")
        else:
            wakes = desk.message(its.world, to, f"The reading of {one.unit} was stopped. End its reader.")  # fmt: skip
            out.append(f"{said}, who rests. This wakes them: {wakes}")
    return {"ok": True, "units": units, "running": [one.id for one in runs]}, out


def _answered(state: Path, its: readings.Known, lead: Address, units: Collection[str], now: float) -> list[str]:  # fmt: skip
    """Whoever lets a piece go on has answered that it got no further. Its writer hears that like every answer."""
    said, out = "Go on, with new rounds", list[str]()
    for ask in its.world.of(lead)[1] if lead[1] else ():
        about = ask.kind == desk.STUCK and ask.text.startswith(readings.STOOD)
        if about and (ask.unit in units or not units):
            # harness: allow-loop-io the pieces of one lead that got no further, a handful at most
            desk.answer(state, its.world, lead, ask.id, said, now)
            to = its.world.now(ask.sender)
            if desk.state_of(its.world, to) not in desk.WORKS:
                wakes = desk.message(its.world, to, f'To "{ask.text}": {said}. What you have handed in gets its reader by itself. After a repair hand in the new commit with `harness desk say --ready`.')  # fmt: skip
                out.append(f"{ask.unit} rests. This wakes them: {wakes}")
    return out


def _stop(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    return _word(opts, state, mine, now, True)


def _go_on(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    return _word(opts, state, mine, now, False)


# ---- "Ready" ------------------------------------------------------------------------------------------------------------


def _author(thread: str, now: float) -> tuple[str, str]:
    """The provider and the model that write here, as T3 has noted them."""
    if ran := t3_runs.model_at(thread, now):
        return ran.instance, ran.model
    return consult.detect_author_provider(), consult.detect_author_model()


def _may(repo: Path, policy: consult.ReviewPolicy, names: Sequence[str]) -> list[list[object]]:  # fmt: skip
    """What this repository says of each reader and these files, for `fresh_readers.allows`. It goes by the line of a model, so it needs
    no T3 that knows the reader: that one may be on another machine. The version is the lead's choice."""
    allowed = policy.allowed_models
    fits = map(consult.paths_allowed(repo, policy, names), allowed)
    return [[x.providerInstanceId, x.model, x.line.lower(), ok] for x, ok in zip(allowed, fits, strict=True)]  # fmt: skip


_SIGNED: Final = {"anthropic.com": "claudeAgent", "openai.com": "codex", "google.com": "antigravity"}  # fmt: skip
_UNSIGNED: Final = frozenset(("codex", "antigravity"))
"""Codex mostly signs nothing, and Gemini never does."""


def _wrote(repo: Path, piece: Piece, mine: Address, world: desk.World) -> tuple[set[str], set[str]]:  # fmt: skip
    """The providers that have surely written this piece, and those that perhaps have. Both are empty if nobody can say it: all that have
    ever worked in this thread count, all its helpers, and each name under a commit."""
    own, names = readings.hands(t3_runs.models_since(mine[1], 0)), readings.helped(mine)
    # What it did on another machine nobody can read here.
    if not own or names is None or mine in {world.now(old) for old in world.moved}:
        return set(), set()
    names |= own
    said = parity.read(repo, "log", "--format=%x00%H %at %(trailers:key=Co-Authored-By,valueonly)", f"{piece.base}..{piece.tip}")  # fmt: skip
    unsigned: dict[str, float] = {}
    for one in said.decode(errors="replace").split("\0")[1:]:
        oid, at, under = one.split(" ", 2)
        signed = {_SIGNED[x] for x in re.findall(r"@(?:[\w-]+\.)*([\w-]+\.com)>", under) if x in _SIGNED}  # fmt: skip
        names |= signed
        if not signed:
            unsigned[oid] = float(at)
    # One that this very thread made while it was on Codex is Codex's. One that was first made in its own folder is of this thread or of a
    # helper, and all of these are in `names`. Of any other nobody can say which of the two it is.
    at_ = {when for (_, when), made in t3_runs.models_at([(mine[1], at) for at in unsigned.values()]).items() if made and made.instance == "codex"}  # fmt: skip
    if at_:
        names.add("codex")
    left = [oid for oid, at in unsigned.items() if at not in at_]
    perhaps = _UNSIGNED if left and not _made_here(repo, mine[1], left) else frozenset[str]()  # fmt: skip
    return names, {*perhaps} - names


_FIRST: Final = re.compile(r"(commit( \([\w-]+\))?|revert): |(merge|pull)\b.*: (Merge made by|In-index merge)")  # fmt: skip
"""How Git's log says of a commit that it was first made here, a merge too. What a merge brings in is told apart by itself."""


def _made_here(repo: Path, thread: str, oids: Sequence[str]) -> bool:
    """Whether each of these commits was first made in this folder, and only this thread works here. A rebase or an amend keeps who has
    made it and when, and what was picked from elsewhere has no such line in Git's log."""
    if not _alone(thread, repo):
        return False
    first = [oid for _, oid, _, why in parity.ref_moves(repo, "HEAD") if _FIRST.match(why)]  # fmt: skip
    keys = {one.key for one in own_changes.left(repo, first).values()}
    return all(one.key in keys for one in own_changes.left(repo, oids).values())


def _changed(repo: Path, start: str, tip: str) -> list[str]:
    raw = parity.read(repo, "diff", "--name-only", "--no-renames", "-z", start, tip)
    return [os.fsdecode(one) for one in raw.split(b"\0") if one]


def looked(state: Path, mine: Address, unit: str, line: Mapping[str, str], now: float) -> Said:  # fmt: skip
    """What was seen is from before the last change. It stops nothing, and what can't be read here says `answer`."""
    zone = words.zone()
    at = promised.seen_at(line["seen"], now, zone) if line["tip"] else None
    with suppress(*readings.broken()):
        repo = Path(parity.read(Path.cwd(), "rev-parse", "--show-toplevel").decode().rstrip("\n"))  # fmt: skip
        begin = own_changes.since(repo, line["branch"], line["tip"]) if at else None
        names = _changed(repo, begin.commit, line["tip"]) if begin and begin.commit else []  # fmt: skip
        # The file's own time and not that of the commit: most people try first and then commit.
        times = [((repo / one).lstat().st_mtime, one) for one in names if (repo / one).is_file()]  # fmt: skip
        last, name = max(times, default=(0.0, ""))
        # It names the minute, so nothing within that one is later.
        if at and last >= at + 60:
            both = [datetime.fromtimestamp(one, zone) for one in (at, last)]
            form = "%H:%M" if both[0].date() == both[1].date() else "%d %b %H:%M"
            hint = [f"What you saw is from {both[0]:{form}}, and `{threads.one_line(name)}` was changed at {both[1]:{form}}. Look once more with this commit, or say why it still holds."]  # fmt: skip
            return {"looked": hint}, hint
    return {}, []


def _around(repo: Path, piece: Piece, last: Reading | None) -> tuple[Piece, list[list[object]]]:  # fmt: skip
    """The same piece with what the reader should look at besides, and who may read it. Before that it is made sure that nothing secret
    goes out. `last` is the last verdict on it, after which only what is new is read. Whoever takes over gets all of it, so who may read
    and what may go out is asked of the whole piece.

    The brief of `harness consult` shows the change, because its reader may not have it. This one has the commit and asks Git
    for it. So only what lies around the files goes along."""
    new = last and last.tip in piece.older and not readings.anew(last)
    start = last.tip if new and last else piece.base
    names = _changed(repo, start, piece.tip)
    whole = _changed(repo, piece.base, piece.tip) if new else names
    there = [name for name in names if (repo / name).exists()]
    scan = WorkspaceScan()
    with workspace_policy.command_scope():
        policy = consult.load_policy(repo)
        rules = scan.for_agents(repo)
        # By this repository's own rules, as the command below says it: fonts and pictures are no secret in a product.
        if hits := scan.range_hits(Repository.at(repo), f"{piece.base}..{piece.tip}"):
            places = ", ".join(dict.fromkeys(f"{hit.path}:{hit.line}" for hit in hits[:5]))  # fmt: skip
            raise desk.No("reading_leak", f"No reader begins, because something in it may not leave this machine: {places}. `harness leak scan --range {piece.base[:12]}..{piece.tip[:12]}` says what.")  # fmt: skip
        found = consult.gather_review_context(repo, there, ruleset=rules, max_doc_chars=0)  # fmt: skip
        may = _may(repo, policy, whole)
    risky = consult.match_high_risk_paths(names, policy)
    around = (
        (
            f"{len(names)} files changed{' since the last reading' if new else ''}",
            names,
        ),  # fmt: skip
        ("Of these the most critical", risky),
        ("Read first how the repository is built", [found["primary_architecture_doc"]]),
        ("Files that name what was changed", found["callers"]),
        ("Tests that belong to it", found["mapped_tests"]),
    )
    return piece._replace(around=tuple((what, _few(names_)) for what, names_ in around)), may  # fmt: skip


def _few(names: Sequence[str]) -> tuple[str, ...]:
    """As many names as help. A name can hold anything, so each is one line without quotes."""
    clean = [threads.one_line(name, 200) for name in names[:NAMES] if name]
    return (*clean, *([f"and {len(names) - NAMES} more"] if len(names) > NAMES else []))


def _saved(state: Path, id_: str) -> Path:
    return readings.calls(state) / f"{id_}.json"


def _shown(call: Row) -> str:
    arguments = json.dumps(call["arguments"], ensure_ascii=False, indent=1)
    return f"`{call['tool']}` with\n{arguments}"


def _again(state: Path, one: Reading) -> Said:
    """The same call once more, for a reader that T3 does not know yet."""
    try:
        call = json.loads(_saved(state, one.id).read_text())
    except OSError, ValueError:
        readings.leave(state, one.id)
        return {"why": "lost"}, ["The call for its reader was lost. Say it once more for a new one."]  # fmt: skip
    return {"id": one.id, "call": call}, [
        f"Its reader was not started yet. Send this call now: {_shown(call)}"
    ]


def _alone(thread: str, repo: Path) -> bool:
    """Whether T3 has this folder as the own one of this thread, and of no other that is open."""
    try:
        own = threads.own_worktree(thread)
    except neighbours.broken():
        return False
    return own is not None and repo.resolve().is_relative_to(own[0])


def ready(
    state: Path, mine: Address, unit: str, line: Mapping[str, str], now: float
) -> Said:
    """What comes next for a commit that is ready: the one call for its reader, or why there is none."""
    readings.look(state, mine, now)
    its = readings.known(state, desk.world(state, mine[0]), now)
    mine_ = [one for one in its.world.lines if one.sender == mine and one.unit == unit]
    if not line["tip"] or not mine_:
        return {"why": "no commit"}, ["There is no commit here, so there is nothing to read."]  # fmt: skip
    lead = its.world.now(mine_[-1].lead)
    repo = Path(parity.read(Path.cwd(), "rev-parse", "--show-toplevel").decode().rstrip("\n"))  # fmt: skip
    base, open_, first = own_changes.began(repo, line["branch"], line["tip"])
    called = own_changes.identity(repo)
    # Whoever reads in the writer's folder hands in the same commit, but later than the writer, and began after it was made.
    before = any(one.tip == line["tip"] and its.world.now(one.sender) != its.world.now(mine) for one in its.world.lines)  # fmt: skip
    # Where more than one thread works, nobody can say whose this commit is. Then it stays until somebody has read it.
    own = first and not before and 0 < threads.born(mine[1]) <= first and _alone(mine[1], repo)  # fmt: skip
    desk.made(state, mine_[-1], called if own else "", now)
    older = open_ - {line["tip"]}
    if open_ and not base:
        return {"why": "alone"}, ["Nothing of this repository is published, so nobody can say where this piece begins. No reader begins."]  # fmt: skip
    if not base:
        return {"why": "published"}, ["This commit is published already, so no reader begins."]  # fmt: skip
    piece = Piece(
        repo, called, line["tip"], base, frozenset(older),
        line["text"], line["unchecked"], line["file"],
        asked=line.get("asked", ""), seen=line.get("seen", ""), different=line.get("different", ""),
    )  # fmt: skip
    by = _author(mine[1], now)
    its = readings.known(state, its.world, now, {line["tip"], *older})

    step = readings.next_step(its, mine, lead, unit, piece)
    # Somebody else has handed in the same commit, and their reader is at it. If that one is stopped, this hand-in still needs one.
    theirs = step.reading and step.reading.state == readings.OPEN and readings.shared(its, step.reading, mine)  # fmt: skip
    if step.why and not step.unnamed and not theirs:
        about = {"id": step.reading.id, "state": step.reading.state} if step.reading else {}  # fmt: skip
        return about or {"why": step.why}, [step.why]
    if silent := fresh_readers.silent(state, lead, mine[0], now):
        return {"why": "silent"}, [silent]
    if step.reading and not theirs:
        return _again(state, step.reading)
    piece, may = _around(repo, piece, readings.last_verdict(its, mine, lead, unit, piece))  # fmt: skip
    hand = fresh_readers.keeps(state, mine, lead, unit, piece, by, _wrote(repo, piece, mine, its.world), may, now)  # fmt: skip
    if theirs and step.reading:
        return {"id": step.reading.id, "state": step.reading.state}, [step.why]
    if fresh_readers.nobody_may(hand):
        why = "its review policy has no reader of another provider than the writer for these files. `[[review.allowed_models]]` in its .harness.toml says whom it has"  # fmt: skip
        return {"why": "reading_not_allowed"}, [f"No reader begins: {why}."]
    plan = its.plan(lead, unit)
    if plan and (why := fresh_readers.unsure(hand, plan.target)):
        return {"why": "unsure"}, [f"No reader begins: {why}."]
    if hand.next:
        return {"why": "begins"}, ["A reader for it is just being started by itself. Its verdict comes to you, and there is nothing to send."]  # fmt: skip
    if step.unnamed:
        return {"why": "unnamed"}, [f"{step.why} If nobody whom they ask by hand is at it in ten minutes, they are asked whether it needs a reader. If it does, one begins by itself, and its verdict comes to you."]  # fmt: skip
    config = paths.resolve()
    asked = plan.target if plan and plan.target != readings.ANY else {}
    own = readings.another(*by, asked) if asked else ""
    place = fresh_readers.asks(config, its, hand, now)
    step = readings.chosen(its, mine, lead, unit, piece, by, place)
    if step.why:
        if not step.waits:
            return {"why": step.why}, [step.why]
        fresh_readers.waits_for(state, hand, fresh_readers.NO_ROOM, now, step.why)
        # The line itself is with the other machines already. Without the reason the one of the lead would wake them for it.
        desk.spread(state, now)
        return {"why": "no_room", "until": step.until, "call": None}, [f"It waits: {step.why}. Its verdict comes to you, and there is nothing to send."]  # fmt: skip

    def lets_go() -> None:
        if step.place:
            places.release(config, step.place.reservation)

    there = step.target.get("environmentId", mine[0]) != mine[0]
    called = neighbours.name_here(state) if there else ""
    if own:
        fresh_readers.waits_for(state, hand, fresh_readers.OWN, now)
    if there and not called:
        lets_go()
        return {"why": "way"}, ["The reader is on another machine, and none of them has said how it reaches this one. So no reader begins. `harness machines` shows who knows whom."]  # fmt: skip
    id_, free = readings.reserve(state, mine, lead, unit, piece, step, by, now)
    if not free:
        lets_go()
        return {"id": id_, "why": "taken"}, ["Somebody else has just asked for a reader of this commit. One is enough."]  # fmt: skip
    try:
        files.ensure_private_dir(readings.calls(state), base=state)
        text = readings.task(id_, unit, piece, step, called)
        call = readings.call(id_, unit, step, text, mine[0])
        files.atomic_write(_saved(state, id_), json.dumps(call).encode(), durable=False)
    except BaseException:
        lets_go()
        readings.leave(state, id_)
        raise
    desk.spread(state, now)
    out = [f"Now it needs its reader, round {step.round} of {readings.ROUNDS}. Send this call as it is: {_shown(call)}"]  # fmt: skip
    out.append("The verdict comes to you, and nobody has to pass it on. If it doesn't begin, another reader does by itself.")  # fmt: skip
    if asked and not step.before and any(step.target.get(key) != asked.get(key) for key in ("providerInstanceId", "model")):  # fmt: skip
        why = own or f"{_who(asked)} has no room right now"
        out.insert(0, f"{why}. So {_who(step.target)} reads it, whose provider has written none of it.")  # fmt: skip
    if edits := sum(state_ != "??" for _, state_ in parity.dirty_entries(repo)):
        out.insert(0, f"{edits} changed files here are not in this commit, so the reader won't see them.")  # fmt: skip
    return {"id": id_, "round": step.round, "call": call}, out


def answer(state: Path, mine: Address, unit: str, line: Mapping[str, str], now: float) -> Said:  # fmt: skip
    """The same, and if it can't be said, why. The line lies on the desk whatever happens here."""
    try:
        found, out = ready(state, mine, unit, line, now)
    except desk.No as exc:
        found, out = {"why": exc.code}, [exc.said]
    except readings.broken() as exc:
        name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        found, out = {"why": name}, [f"The call for its reader can't be made right now ({name}). Your line lies on the desk all the same."]  # fmt: skip
    return {"reading": found}, out


# ---- How long they wait -------------------------------------------------------------------------------------------------


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="harness readings", allow_abbrev=False, description="How long the hand-ins of all machines waited until a reader looked at them, what they waited for, and which wait now.")  # fmt: skip
    parser.add_argument("--days", type=int, default=7, metavar="N", help="these days against the same number before them")  # fmt: skip
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days begins at 1")
    config, now = paths.resolve(), time.time()
    since = now - args.days * 86_400
    waits, missing = _everywhere(config, 2 * since - now, now)
    parts = [[one for one in waits if one.at > since], [one for one in waits if one.at <= since]]  # fmt: skip
    this, before = (fresh_readers.counted(part, now) for part in parts)
    open_ = [one for one in parts[0] if not one.began and not one.over]
    out = [_counts(f"The last {args.days} days", this), _counts("As many days before", before)]  # fmt: skip
    if this["causes"]:
        out.append("What they waited for: " + ", ".join(f"{fresh_readers.CAUSES.get(code, code)} ({n})" for code, n in this["causes"].items()) + ".")  # fmt: skip
    out += ["No reader is known of:"] if open_ else []
    out += [f"  {one.unit}, {one.tip[:12]}, for {neighbours.since(now - one.at)}{f': {one.why}' if one.why else ''}" for one in open_]  # fmt: skip
    out += ["Not in it:", *(f"  {one}" for one in missing)] if missing else []
    if args.json:
        out = [json.dumps({"ok": True, "days": args.days, "now": this, "before": before, "open": [one._asdict() for one in open_], "missing": missing})]  # fmt: skip
    print("\n".join(out))
    return 0


def _everywhere(config: paths.HarnessPaths, since: float, now: float) -> tuple[list[fresh_readers.Wait], list[str]]:  # fmt: skip
    """The hand-ins of all machines, asked at the same time, and what is missing."""
    ask: Row = {"do": "reader-waits", "since": since}
    # Whoever hasn't been heard for so long doesn't answer now either, and would hold up all others.
    with neighbours.opened(config.state) as db:
        heard = dict(db.execute("SELECT id, heard FROM machines")) if db else {}
    names = {id_: name for id_, name in kept_messages.places(config.state).items()}
    quiet = [name for id_, name in names.items() if now - heard.get(id_, 0) > neighbours.SILENT_S]  # fmt: skip
    missing = [f"{name}: not heard for a while" for name in quiet]

    def one(name: str) -> Row | str:
        try:
            return handed.there(config, name, ask)
        except HarnessError as exc:
            said = getattr(exc, "said", "") or exc.code
            return f"{name}: " + ("its harness is older and doesn't know this yet" if "(KeyError)" in said else threads.one_line(said, 120))  # fmt: skip

    with ThreadPoolExecutor(8) as pool:
        said = [*pool.map(one, ["", *(name for name in names.values() if name not in quiet)])]  # fmt: skip
    missing += [x for x in said if isinstance(x, str)]
    rows = [fresh_readers.Wait(*row) for x in said if not isinstance(x, str) for row in x["waits"]]  # fmt: skip
    return sorted(rows, key=lambda one: one.at), missing


def _counts(when: str, of: Row) -> str:
    if not of["hand_ins"]:
        return f"{when}: no hand-in is known."
    hours = f", {of['over_an_hour']} waited over an hour" if of["over_an_hour"] else ""
    away = f" {of['put_away']} were put away or replaced without a reader." if of["put_away"] else ""  # fmt: skip
    left = f" Of {of['unread']} no reader is known." if of["unread"] else ""
    return f"{when}: {of['hand_ins']} hand-ins, and a reader looked at {of['read']}. Half of them waited {of['half_min']} min at most, nine of ten {of['nine_of_ten_min']} min{hours}.{away}{left}"  # fmt: skip
