"""The part of `harness desk` that brings a finished piece to its reader: the plan of the lead, the stop, and the one call that
"ready" is answered with."""

import argparse
import json
import os
from collections.abc import Collection, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import (
    consult,
    desk,
    files,
    neighbours,
    own_changes,
    parity,
    paths,
    radar,
    readings,
    t3_runs,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.review import WorkspaceScan
from harness_core.neighbours import Row
from harness_core.readings import Piece, Reading, Step
from harness_core.threads import Address

type Said = tuple[Row, list[str]]

ANYBODY: Final = ("stop", "go-on")
"""These also work in a shell without a thread, so that a person can say them. They then count for all."""


def add(sub: Any) -> Mapping[str, Any]:
    plan = sub.add_parser(
        "plan", allow_abbrev=False, help="as a lead: who reads what is ready"
    )
    how = plan.add_mutually_exclusive_group()
    how.add_argument("--reader", default="", metavar="TARGET", help="as JSON, the target that T3's delegate_task takes")  # fmt: skip
    how.add_argument("--with", dest="joined", default="", metavar="UNIT", help="it is read together with this one")  # fmt: skip
    how.add_argument("--nobody", action="store_true", help="nobody has to read it")
    plan.add_argument("--unit", action="append", default=[], help="only for this one. Without it for all of yours")  # fmt: skip
    stop = sub.add_parser("stop", allow_abbrev=False, help="no reader begins any more")
    on = sub.add_parser("go-on", allow_abbrev=False, help="readers may begin again, with new rounds")  # fmt: skip
    for one in (stop, on):
        one.add_argument("units", nargs="*", metavar="UNIT", help="without a name: all")
    for one in (plan, stop, on):
        one.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return {"plan": _plan, "stop": _stop, "go-on": _go_on}


def _tell_others(state: Path, now: float) -> None:
    with suppress(*neighbours.broken()):
        if neighbours.wants(state, str(Path.home()), now):
            neighbours.begin()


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
        _tell_others(state, now)
        if target:
            out.append(f"{_who(target)} reads {named}. Whoever says `--ready` gets the call for it.")  # fmt: skip
            if not target.get("options"):
                out.append("It has no effort option, so T3 takes its default, which is low.")  # fmt: skip
        elif joined:
            out.append(f"{named}: read together with {joined}. Whoever says `--ready` for {joined} gets the one call.")  # fmt: skip
        else:
            out.append(f"Nobody has to read {named}.")
    its = readings.known(state, desk.world(state, mine[0]), now)
    plans = [one for one in its.plans if its.world.now(one.lead) == mine]
    if not out:
        for one in sorted(plans, key=lambda one: one.unit):
            how = f"read with {one.joined}" if one.joined else _who(one.target) or "nobody has to read it"  # fmt: skip
            out.append(f"{one.unit or 'All others'}: {how}")
    rows = [one._asdict() for one in plans]
    return {"ok": True, "plans": rows}, out or [
        "You have named no reader, so nothing that is ready is read by itself: harness desk plan --reader TARGET"
    ]


def _who(target: Row) -> str:
    if not target:
        return ""
    options = " ".join(str(value) for value in target.get("options", {}).values())
    return f"{target['providerInstanceId']}/{target['model']} {options}".strip()


def _word(opts: argparse.Namespace, state: Path, mine: Address, now: float, stops: bool) -> Said:  # fmt: skip
    units = _units(opts.units)
    readings.says(state, mine, units, stops, now)
    _tell_others(state, now)
    its = readings.known(state, desk.world(state, mine[0]), now)
    whose = "" if mine[1] else ", whoever leads it"
    named = ", ".join(units) or ("every unit" if whose else "all your units")
    if not stops:
        still = [unit for unit in units if its.stopped(mine, unit)]
        out = [f"Readers may begin again for {named}{whose}, with {readings.ROUNDS} new rounds."]  # fmt: skip
        if still:
            out.append(f"But {', '.join(still)} was also stopped by somebody at a shell. Only they lift that.")  # fmt: skip
        return {"ok": True, "units": units, "stopped": bool(still)}, out
    out = [f"No reader begins any more for {named}{whose}. `harness desk go-on` lifts it."]  # fmt: skip
    runs = [one for one in its.readings if one.state == readings.OPEN and one.began]
    runs = [one for one in runs if its.stopped(its.world.now(one.lead), one.unit)]
    for one in runs:
        to = its.world.now(one.writer)
        said = f"{one.unit}: its reader {one.model} has run for {neighbours.since(now - one.when)}. Only its writer can end it"  # fmt: skip
        if desk.state_of(its.world, to) in desk.WORKS:
            out.append(f"{said}, and reads that at the next step.")
        else:
            wakes = desk.message(its.world, to, f"The reading of {one.unit} was stopped. End its reader.")  # fmt: skip
            out.append(f"{said}, and rests. This wakes them: {wakes}")
    return {"ok": True, "units": units, "running": [one.id for one in runs]}, out


def _stop(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    return _word(opts, state, mine, now, True)


def _go_on(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    return _word(opts, state, mine, now, False)


# ---- "Ready" ------------------------------------------------------------------------------------------------------------


def _began(repo: Path, branch: str, tip: str) -> tuple[str, set[str]]:
    """From which commit on everything has to be read, and all commits of the branch that are not published yet.

    What the branch has made itself is always in it. What it took over in between is too, because nobody can tell for sure
    that somebody else has read it."""
    published, _ = own_changes.published(repo, (), ())
    open_ = own_changes.commits(repo, [tip], published)
    if not open_:
        return "", set()
    logs = [own_changes.read_log(parity.ref_moves(repo, "HEAD"))]
    if branch:
        logs.append(own_changes.read_log(parity.ref_moves(repo, f"refs/heads/{branch}")))  # fmt: skip
    made = {oid for log in logs for oid in log.made}
    gone = own_changes.left(repo, made - open_.keys())
    keys = {(open_.get(oid) or gone[oid]).key for oid in made if oid in open_ or oid in gone}  # fmt: skip
    base, at = "", tip
    while commit := open_.get(at):
        parent = commit.parents[0] if commit.parents else ""
        if len(commit.parents) < 2 and commit.key in keys:
            base = parent
        at = parent
    if not base or base not in open_:
        # It builds on what is published, or nobody knows what is its own. Then it is all that is not published.
        raw = parity.read(repo, "merge-base", tip, *published, missing=True).decode()
        base = raw.split()[0] if raw.split() else at
    return base, open_.keys() - {tip}


def _author(thread: str, now: float) -> tuple[str, str]:
    """The provider and the model that write here, as T3 has noted them."""
    if ran := t3_runs.model_at(thread, now):
        return ran.instance, ran.model
    return consult.detect_author_provider(), consult.detect_author_model()


def _silent(state: Path, lead: Address, here: str, now: float) -> str:
    """A stop of a lead whose machine nobody hears would be missed. So it doesn't count as "not stopped"."""
    if lead[0] == here:
        return ""
    with neighbours.opened(state) as db:
        ask = "SELECT name, heard FROM machines WHERE id = ?"
        row = db.execute(ask, (lead[0],)).fetchone() if db else None
    if row and now - row[1] < neighbours.SILENT_S:
        return ""
    long = f"for {neighbours.since(now - row[1])}" if row else "yet"
    return f"Nobody here has heard from your lead's machine {long}, so nobody knows whether it was stopped. No reader begins."  # fmt: skip


def _brief(repo: Path, piece: Piece, step: Step, by: tuple[str, str]) -> str:
    """What `harness consult` writes about these files. It is also the check that nothing secret goes out, and that this
    repository allows this reader."""
    start = step.before.tip if step.before and step.before.tip in piece.older else piece.base  # fmt: skip
    raw = parity.read(repo, "diff", "--name-only", "--no-renames", "-z", start, piece.tip)  # fmt: skip
    names = [name for one in raw.split(b"\0") if one and (repo / (name := os.fsdecode(one))).exists()]  # fmt: skip
    who = step.target["providerInstanceId"]
    try:
        with workspace_policy.command_scope():
            packet = consult.build_consult_packet(
                *(paths.resolve(), repo, radar.current_actor()),
                raw_paths=names or ["."],
                author_provider=by[0],
                author_model=by[1],
                prefer_provider=who,
                ruleset=WorkspaceScan().ruleset(repo),
            )
    except consult.ReviewerUnavailable as exc:
        raise desk.No(exc.code, f"No reader begins: {exc.hint}") from None
    if hits := packet["leak_hits"]:
        places = ", ".join(f"{hit['path']}:{hit['line']}" for hit in hits[:5])
        raise desk.No("reading_leak", f"No reader begins, because something in it may not leave this machine: {places}. `harness leak scan` says what.")  # fmt: skip
    allowed = packet["selection"]["target"]
    if any(allowed[key] != step.target[key] for key in ("providerInstanceId", "model")):
        raise desk.No("reading_not_allowed", f"No reader begins: the plan names {_who(step.target)}, and this repository's review policy gives {_who(allowed)} for these files.")  # fmt: skip
    return str(packet["brief"])


def _saved(state: Path, id_: str) -> Path:
    return readings.briefs(state) / f"{id_}.json"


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


def ready(state: Path, mine: Address, unit: str, line: Mapping[str, str], now: float, start: str = "") -> Said:  # fmt: skip
    """What comes next for a commit that is ready: the one call for its reader, or why there is none."""
    readings.look(state, mine, now)
    its = readings.known(state, desk.world(state, mine[0]), now)
    mine_ = [one for one in its.world.lines if one.sender == mine and one.unit == unit]
    if not line["tip"] or not mine_:
        return {"why": "no commit"}, ["There is no commit here, so there is nothing to read."]  # fmt: skip
    lead = its.world.now(mine_[-1].lead)
    repo = Path(parity.read(Path.cwd(), "rev-parse", "--show-toplevel").decode().rstrip("\n"))  # fmt: skip
    base, older = _began(repo, line["branch"], line["tip"])
    if start:
        base = parity.read(repo, "rev-parse", "--verify", "--end-of-options", f"{start}^{{commit}}").decode().strip()  # fmt: skip
    if not base:
        return {"why": "published"}, ["This commit is published already, so no reader begins."]  # fmt: skip
    piece = Piece(repo, own_changes.identity(repo), line["tip"], base, frozenset(older), line["text"], line["unchecked"], line["file"])  # fmt: skip
    by = _author(mine[1], now)
    step = readings.next_step(its, mine, lead, unit, piece, by)
    if one := step.reading:
        own = its.world.now(one.writer) == mine and one.writer[0] == mine[0]
        if one.state == readings.OPEN and not one.began and own:
            return _again(state, one)
        return {"id": one.id, "state": one.state}, [step.why]
    if step.why:
        return {"why": step.why}, [step.why]
    if silent := _silent(state, lead, mine[0], now):
        return {"why": "silent"}, [silent]
    there = step.target.get("environmentId", mine[0]) != mine[0]
    called = neighbours.name_here(state) if there else ""
    if there and not called:
        return {"why": "way"}, ["The reader is on another machine, and none of them has said how it reaches this one. So no reader begins. `harness machines` shows who knows whom."]  # fmt: skip
    brief = _brief(repo, piece, step, by)
    since = its.renewed(lead, unit)
    before = its.piece(mine, lead, unit, piece.repo, piece.older)
    round_ = readings.rounds([one for one in before if one.when > since]) + 1
    id_, free = readings.reserve(state, mine, lead, unit, piece, step, round_, by, its.renewed(lead, unit, plans=False), now)  # fmt: skip
    if not free:
        return {"id": id_, "why": "taken"}, ["Somebody else has just asked for a reader of this commit. One is enough."]  # fmt: skip
    try:
        folder = readings.briefs(state)
        files.ensure_private_dir(folder, base=state)
        at = folder / f"{id_}.md"
        files.atomic_write(at, brief.encode(), durable=False)
        text = readings.task(id_, unit, piece, step, None if step.before else at, called)  # fmt: skip
        call = readings.call(id_, unit, round_, step, text, mine[0])
        files.atomic_write(_saved(state, id_), json.dumps(call).encode(), durable=False)
    except BaseException:
        readings.leave(state, id_)
        raise
    out = [f"Now it needs its reader, round {round_} of {readings.ROUNDS}. Send this call as it is: {_shown(call)}"]  # fmt: skip
    out.append("The verdict comes to you. Your lead sees it on the desk.")
    if edits := sum(state_ != "??" for state_, _ in parity.dirty_entries(repo)):
        out.insert(0, f"{edits} changed files here are not in this commit, so the reader won't see them.")  # fmt: skip
    return {"id": id_, "round": round_, "call": call}, out


def answer(state: Path, mine: Address, unit: str, line: Mapping[str, str], now: float, start: str) -> Said:  # fmt: skip
    """The same, and if it can't be said, why. The line lies on the desk whatever happens here."""
    try:
        return ready(state, mine, unit, line, now, start)
    except desk.No as exc:
        return {"why": exc.code}, [exc.said]
    except readings.broken() as exc:
        name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        return {"why": name}, [f"The call for its reader can't be made right now ({name}). Your line lies on the desk all the same."]  # fmt: skip
