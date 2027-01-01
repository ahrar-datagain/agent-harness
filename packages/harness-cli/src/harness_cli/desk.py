import argparse
import json
import os
import re
import shlex
import sqlite3
import time
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import chdir, suppress
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from harness_cli import graph, reach, readings, rule_tries, words
from harness_core import (
    board,
    desk,
    goes_on,
    in_hand,
    leading,
    own_changes,
    parity,
    paths,
    ready_hand,
    threads,
    ticket_of,
    ticket_starts,
    who_hears,
    workspace_policy,
)
from harness_core import readings as core
from harness_core import words as desk_words
from harness_core.errors import HarnessError
from harness_core.neighbours import since
from harness_core.threads import Address

if TYPE_CHECKING:
    from harness_core import live

_SAY = """harness desk say "What holds now, in one sentence"
       harness desk say "What it does" --ready --asked "..." --seen "..." --not-done "..." --different "..." --people "..."
       harness desk say --word "Question?" --until-then "What I do\""""
_ABOUT = """\
As an agent, your lead is your subject captain when one is assigned.
  harness desk say "What holds now, in one sentence"            a report, which waits for a break
  harness desk say "What it does" --ready --asked "..." --seen "..." --not-done "..." --different "..." --people "..."
                                                                handed in, with your branch and its commit
  harness desk say --before FILE --now FILE                     what came out before your change and what comes out now, for people
  harness desk say --word "Question?" --until-then "What I do"  your lead's word is needed
  harness desk say --stuck "Why"                                you can't go on
  harness desk say --dont "Don't release before ..."            it must not happen yet, or is wrong
  harness desk close ID                                         it is answered, or no longer holds
  harness desk say --people "What people can do or see now"     set or correct the title. Say 'nothing' if only agents notice it

A newer line takes the place of the last one of the same unit. What is open stays open.

For anyone:
  harness desk graph [PROJECT] [--all]   every open piece under its ticket: who is at it, what it waits for, what comes next
  harness desk units [PROJECT] [--all]   latest line, branch and commit of each unit, newest first
  harness desk who-read BASE..TIP        which of these commits have a reader's yes, and where it stands

As a subject captain or the lead of an unassigned piece:
  harness desk                      what lies there. At a shell without a thread: what no lead hears of
  harness desk answer ID "..."      answers a question, or lifts a don't
  harness desk take UNIT ...        this line is dealt with. The next one of that unit comes back by itself
  harness desk let-go-on ID ... --with PROVIDER    stopped threads go on with it, from their own machine and at its pace
  harness desk take-over THREAD     you lead in the place of that thread now: its desk is yours, and its project
  harness desk mine                 preview the threads you could take over. Add --yes to take the listed threads
  harness desk plan --reader any [--unit UNIT]   who reads what is ready: whoever has room, or a TARGET. One begins by itself for whoever says "ready"
  harness desk stop NAME ...        drop a piece: it leaves every desk and the page, and nobody reads it. `go-on` takes that back
  harness desk stop                 no reader begins any more. `go-on` lifts it. Both also work without a thread

For the project lead:
  harness desk take-over project    you lead all of this project: what is about the whole of it comes to you, once said
  harness desk take-over machines   what the harness itself knows to be broken on our machines comes to you

What the owner has said:
  harness desk open                 what is open, and what became of the rest
  harness desk note WORD ...        says what became of a word (harness desk note --help)
"""


type Said = tuple[dict[str, Any], list[str]]
type Does = Callable[[argparse.Namespace, Path, Address, float], Said]
MORE: tuple[Callable[[Any], Mapping[str, Does]], ...] = (
    readings.add,
    readings.comparison,
    words.add,
    graph.add,
)
type Next = Callable[[Path, Address, str, Mapping[str, str], float], Said]
READY: tuple[Next, ...] = (
    readings.looked,
    readings.answer,
    reach.beside,
    rule_tries.asks,
)


def _branch(here: Path) -> tuple[str, str]:
    with suppress(HarnessError, OSError):
        name = parity.read(here, "branch", "--show-current").decode()
        return threads.one_line(name), parity.read(here, "rev-parse", "HEAD").decode().strip()
    return "", ""


def _parents(world: desk.World, *also: Address) -> None:
    missing = [
        thread for machine, thread in world.states.keys() | world.rested.keys() | set(also) if machine == world.here and (machine, thread) not in world.led
    ]
    if missing:
        world.led.update({(world.here, thread): lead for thread, (_, lead) in desk.begun(missing).items() if lead})
        world.known = None


def _lead(state: Path, world: desk.World, mine: Address, given: Address | None) -> tuple[str, Address]:
    if not world.repos.get(mine) and (given or world.heirs):
        world.repos[mine], world.known = desk.works_in(Path.cwd()), None
    title, lead = desk.lead_of(state, world, mine)
    if (made := mine[1].startswith(desk.MADE)) and lead in (None, desk.NOBODY):
        lead = ticket_starts.leads_of(world, desk.works_in(Path.cwd())) or desk.NOBODY
    lead = given or lead
    if not lead or (lead == desk.NOBODY and not made):
        if who_hears.uncertain(world, mine, given):
            raise desk.No(
                "desk_no_lead",
                "The project of an earlier report cannot be confirmed. Name a known lead with --to THREAD.",
            )
        raise desk.No(
            "desk_no_lead",
            "Nobody has given this thread its work, so name your lead once: --to THREAD, and --at MACHINE for another machine.",
        )
    if world.now(lead) == mine:
        raise desk.No("desk_no_lead", "This is your own desk. Name another thread.")
    return title, lead


_FILE = "What needs more goes into a file: --file PATH."
_UNIT, _FILES = 60, 200
_ASKS = {
    desk.WORD: "the question",
    desk.STUCK: "why you are stuck",
    desk.DONT: "what must not happen",
}
_CLAIMS = {
    "asked": "the original request word for word, or 'nobody asked for it, because ...'",
    "seen": "what you used, where, when, and what came out",
    "not_done": "what the order asked for that is still missing",
    "different": "what you did differently from the order and why",
    "people": "what is new for a person who uses the program, in their words, or 'nothing' if only agents notice it",
}


_MOST = {
    "asked": desk.LETTERS,
    "seen": desk.LETTERS,
    "not_done": 160,
    "different": 160,
    "people": board.SAID,
}


class _Texts:
    def __init__(self) -> None:
        self.no: list[desk.No] = []
        self.refused = False
        self.form = ""

    def __call__(self, text: str, what: str, most: int = desk.LETTERS, more: str = "", *, literal: bool = False) -> str:
        return self.sees(lambda: desk.clean(text, what, most, more, literal=literal), "")

    def sees[T](self, look: Callable[[], T], otherwise: T) -> T:
        try:
            return look()
        except desk.No as exc:
            self.no.append(exc)
            self.refused = True
            return otherwise

    def lacks(self, code: str, said: str) -> None:
        self.no.append(desk.No(code, said))

    def settles(self) -> None:
        if self.no:
            said = [*(one.said for one in self.no), *([self.form] if self.form and not self.refused else [])]
            raise desk.No(self.no[0].code, "\n".join(dict.fromkeys(said)))


def _hand_in(opts: argparse.Namespace, texts: _Texts) -> dict[str, str]:
    answers: dict[str, str] = {}
    missing: list[str] = []
    for name, what in _CLAIMS.items():
        text: str = getattr(opts, name)
        if name == "people" and threads.one_line(text):
            answers[name] = texts.sees(partial(board.fits, text), "")
        elif text and (not opts.ready or threads.one_line(text)):
            answers[name] = texts(text, what, _MOST[name], literal=name in ("asked", "seen"))
        else:
            answers[name] = ""
            missing.append(name)
    if opts.ready and missing:
        flags = ", ".join(f"--{name.replace('_', '-')}" for name in missing)
        args = [
            f"--{name.replace('_', '-')}={value}"
            for name, value in (vars(opts) | dict.fromkeys(missing, "")).items()
            if name not in ("action", "ready", "json", "text") and (value or name in missing)
        ]
        command = ["harness", "desk", "say", "--ready", *args, "--", opts.text]
        if opts.json:
            command.insert(3, "--json")
        texts.form = shlex.join(command)
        texts.lacks(
            "desk_missing_claims",
            f"Missing {flags}. Fill in the empty answers. For --asked, quote the request or explain why nobody asked. "
            f"For --people, say {_CLAIMS['people']}. "
            "Use 'nothing' for the other answers where it fits.",
        )
    return answers


type Outputs = tuple[str, str, list[str]]


def _outputs(opts: argparse.Namespace, texts: _Texts) -> Outputs:
    word, colon, reason = opts.before.partition(":")
    if colon and word.strip().casefold() == board.NOTHING and not opts.now:
        why = texts(reason, "why it can't be shown", board.WIDTH)
        return "", texts.sees(partial(board.fits, why), "") if why else "", []
    if bool(opts.before) != bool(opts.now):
        texts.lacks(
            "desk_one_output",
            f"Name both files, --before FILE and --now FILE, or neither. For what didn't exist: --before {board.NOTHING}. If you can't show it, use --before 'nothing: WHY' alone.",
        )
    if not opts.before or not opts.now:
        return "", "", []
    before = texts.sees(partial(board.output, opts.before, "--before"), ("", ""))
    after = texts.sees(partial(board.output, opts.now, "--now"), ("", ""))
    return before[0], after[0], [*filter(None, (before[1], after[1]))]


def _our_words(people: str, words: list[str]) -> list[str]:
    found: list[str] = []
    for word in dict.fromkeys(word.strip().casefold() for word in words):
        pattern = r"hand-in|hand(?:ed)? in" if word == "hand-in" else re.escape(word)
        if word and re.search(rf"(?<!\w)(?:{pattern})s?(?!\w)", people, re.I):
            found.append(word)
    return found


def _question(state: Path, tip: str, people: str, named: str, now: float) -> str:
    try:
        words = workspace_policy.load_section(Path.cwd(), "people").get("our_words", [])
        if not isinstance(words, list) or not all(isinstance(w, str) and w.strip() and w.isprintable() for w in cast(list[object], words)):
            return "Handed in. In .harness.toml, people.our_words needs a list of words."
        if not (found := _our_words(people, cast(list[str], words))):
            return ""
        with desk.writing(state) as db:
            ask = "INSERT OR IGNORE INTO desk_told(thread, what, at) VALUES('harness:people', ?, ?)"
            if not db.execute(ask, (tip, now)).rowcount:
                return ""
    except (HarnessError, OSError, sqlite3.Error) as exc:
        return f"Handed in. Couldn't check the sentence for project words ({type(exc).__name__})."
    return f'You used {", ".join(found)}. What can a person who uses the program do or see now that they couldn’t before? Say it in their words with `harness desk say --people "…"{named}`. If only agents notice it, say "nothing".'


def _beside(opts: argparse.Namespace, state: Path, mine: Address, now: float, world: desk.World, unit: str, repos: list[Path], outputs: Outputs) -> Said:
    own = None
    with suppress(HarnessError, OSError, sqlite3.Error, ValueError):
        own = threads.own_worktree(mine[1])
    others = {line.tip for line in world.lines if world.now(line.sender) != world.now(mine)}
    picked: dict[Path, tuple[str, str]] = {}
    dirty, broken = parity.apart(repos, parity.dirty_entries)
    left = [f"{repo.name}/{name}" for repo, rows in dirty.items() for name, _ in rows]
    for repo in dirty:
        if not own or own[0] != repo.parent or not (repo / ".git").is_file():
            continue
        branch, tip = _branch(repo)
        if not branch or not tip or tip in others:
            continue
        with suppress(HarnessError, OSError, ValueError):
            if own_changes.made_here(repo, branch, tip):
                base, _, first = own_changes.began(repo, branch, tip)
                if base and 0 < own[1] <= first:
                    picked[repo] = branch, tip
    note = f" Uncommitted, left out: {', '.join(path if path.isprintable() else repr(path) for path in left)}." if left else ""
    names: dict[Path, str] = {}
    for repo in picked:
        suffix = f" · {repo.name}" if len(picked) > 1 else ""
        names[repo] = desk.clean(threads.one_line(unit, max(1, _UNIT - len(suffix))) + suffix, "the unit", _UNIT)
    units = {tip: names[repo] for repo, (_, tip) in picked.items()}
    if not picked or broken or len(set(names.values())) != len(picked) or len(units) != len(picked):
        where = " or ".join(repo.name for repo in repos)
        raise desk.No("desk_no_commit", f"Nothing handed in. Run `harness desk say --ready` inside the repository you changed ({where}).{note}")
    order = list(picked.items())
    if len(picked) > 1:
        fresh = ready_hand.preflight(state, world, mine, units)
        order.sort(key=lambda member: member[1][1] in fresh)
    results: dict[str, Any] = {}
    lines: dict[str, list[str]] = {}
    for repo, head in order:
        child = argparse.Namespace(**(vars(opts) | {"unit": names[repo], "file": str(Path("..") / opts.file) if opts.file else ""}))
        with chdir(repo):
            answer, more = _say(child, state, mine, now, expected=head, outputs=outputs)
        results[repo.name] = answer | {"branch": head[0], "tip": head[1]}
        for line in more:
            lines.setdefault(line, []).append(repo.name)
    if len(picked) > 1:
        from harness_core import live_pair

        ids, missing = parity.apart(picked, own_changes.identity)
        parts = {ids[repo]: picked[repo][1] for repo in ids}
        if not missing and len(parts) == len(picked) and all(parts):
            repeated = all(one.get("reading", {}).get("why") == "saved" for one in results.values())
            if not repeated or live_pair.groups(world, tuple(parts)).get(live_pair.key(parts)) != parts:
                live_pair.record(state, parts, now)
    taken = ", ".join(f"{repo.name} {tip[:12]}" for repo, (_, tip) in picked.items())
    details = [line if len(in_) == len(picked) else f"{', '.join(in_)}: {line}" for line, in_ in lines.items()]
    return {"ok": True, "repositories": results, "uncommitted": left}, [f"Handed in {taken}.{note}", *details]


def _say(opts: argparse.Namespace, state: Path, mine: Address, now: float, *, expected: tuple[str, str] | None = None, outputs: Outputs | None = None) -> Said:
    texts = _Texts()
    claims = _hand_in(opts, texts)
    outputs = outputs or _outputs(opts, texts)
    people, (before, comes, cut) = claims.pop("people"), outputs
    asked, seen = claims["asked"], claims["seen"]
    unchecked, different = claims["not_done"], claims["different"]
    asks: dict[str, tuple[str, str]] = {}
    then = texts(opts.until_then, "what you do until then", more=_FILE) if opts.until_then else ""
    for kind in desk.KINDS:
        if said := getattr(opts, kind):
            asks[kind] = (
                texts(said, _ASKS[kind], more=_FILE),
                "" if kind == desk.DONT else then,
            )
    if desk.WORD in asks and not opts.until_then:
        texts.lacks(
            "desk_until_then",
            'Say what you do until you have the answer: --until-then "...". Wait only if it can\'t be undone.',
        )
    if not opts.text and (opts.ready or any(claims.values()) or opts.file):
        texts.lacks("desk_empty", "Say in one sentence what is ready, or what the file is about.")
    if not opts.text and not asks and not opts.people and not opts.before:
        texts.lacks("desk_empty", 'Say what holds now: harness desk say "..."')
    if comes and not opts.ready and (opts.text or asks):
        texts.lacks(
            "desk_outputs_alone",
            "What came out before and now belongs to a commit that is handed in. Say --before and --now with --ready, or alone: then they go to the last commit you handed in.",
        )
    text = texts(opts.text, "the line", more=_FILE) if opts.text else ""
    file = texts(opts.file, "the file", _FILES) if opts.file else ""
    unit = texts(opts.unit, "the unit", _UNIT) if opts.unit else ""
    given = texts.sees(lambda: desk.address(opts.at or mine[0], opts.to), None) if opts.to else None
    texts.settles()
    world = desk.world(state, mine[0])
    given = world.typed(given) if given else None
    if world.heirs or mine not in world.states or (given and given[0] == mine[0] and given not in world.states):
        who_hears.fresh(world)
    if given and text:
        _parents(world, given, world.now(given))
    elif world.heirs and world.fresh:
        _parents(world, mine)
    title, lead = _lead(state, world, mine, given)
    missing = not given and who_hears.missing_subject(world, mine)
    unit = unit or desk.clean(desk.unit_of(title) or mine[1], "the unit", _UNIT)
    here = Path.cwd()
    branch, tip = _branch(here) if text else ("", "")
    if expected and expected != (branch, tip):
        raise desk.No("desk_moved", f"{here.name} changed while handing in. Check it and try again.")
    if opts.ready and not tip and not (here / ".git").exists() and (repos := parity.members(here)):
        return _beside(opts, state, mine, now, world, unit, repos, outputs)
    its = board.Shown(people, before, comes)
    about = {"text": text, "unchecked": unchecked, "asked": asked, "seen": seen, "different": different, "file": file, "branch": branch, "tip": tip}
    if opts.ready and tip:
        prior = ready_hand.begin(state, world, mine, lead, unit, now, about, its, not given and not asks)
        if prior:
            attempt, complete = prior
            reply = {"ok": True, "unit": unit, "lead": list(lead), "ids": []}
            if complete:
                return {**reply, "reading": {"why": "saved", "at": attempt.at}}, ["This hand-in is already saved. No review or decision has been repeated."]
            result, lines = readings.ready(state, mine, unit, about, now, again=attempt)
            if result.get("why") != "restored":
                raise desk.No("ready_unconfirmed", "The interrupted hand-in could not be completed. Check with your captain.")
            return {**reply, "reading": result}, lines
    added = _ADDED if before else "People will see why this change can't be shown."
    if not opts.ready and (people or comes):
        if not board.adds(state, mine, unit, its, now) and comes:
            raise desk.No(
                "desk_not_handed_in",
                f"No commit of {unit} is handed in here yet, so there is nothing to add them to. Say them with --ready, or name another one with --unit.",
            )
    noticed = not board.unnoticed(people)
    other = noticed and board.describe(state, mine, unit, people, now)
    if not text and not asks:
        desk.spread(state, now)
        out = [f"Saved the sentence for people: {people}"] if noticed else []
        if people and not noticed:
            out.append("No title for this change on the project page.")
        out += [board.OTHER] if other else []
        out += [added, *cut] if comes else []
        return {"ok": True, "unit": unit, "people": people}, out
    naming = world if given and text and who_hears.names(world, mine, given) and (opts.ready or not who_hears.answers(world, mine, given)) else None
    if not given and who_hears.new_subject(world, mine):
        naming = world
    uncertain = not naming and (not given or text) and who_hears.uncertain(world, mine, given)
    puts_off = who_hears.above(world, mine, lead) and not opts.ready and not asks.keys() - {desk.STUCK}
    commit = ""
    if opts.ready and tip:
        with suppress(HarnessError, OSError, ValueError):
            commit = parity.read(Path.cwd(), "log", "-1", "--first-parent", "--no-merges", "--format=%s", tip).decode()
    ticket = ticket_of.of_hand(state, mine[1], opts.unit or "", commit, world.keys) if opts.ready else ""
    original_lead = lead
    ids = desk.say(
        *(state, mine, lead, unit, now),
        text=text,
        ready=opts.ready,
        unchecked=unchecked,
        asked=asked,
        seen=seen,
        different=different,
        branch=branch,
        tip=tip,
        ticket=ticket,
        file=file,
        asks=asks,
        naming=naming,
        directed=given is not None,
    )
    if opts.ready and tip:
        last = world.newest.get((mine, unit))
        repair = last.tip if last and world.verdicts.get(last.tip) == core.FIX else ""
        board.handed(state, mine, unit, tip, now, its, repair_of=repair)
        with suppress(HarnessError, OSError, sqlite3.Error, ValueError):
            ticket_of.handed(state, mine[1], commit, now)
    desk.spread(state, now)
    world = desk.world(state, mine[0])
    who_hears.fresh(world)
    if not given:
        lead = who_hears.brought(world, mine, lead, now, route=desk.FOLLOW)
    found = who_hears.hears(world, lead, x=mine, hold=desk.DONT in asks)
    pending = dict(zip(asks, ids, strict=True))
    kept = ""
    if desk.DONT in asks and found.whom == mine:
        kept = pending.pop(desk.DONT)
        if pending:
            found = who_hears.hears(world, lead, x=mine)
    to = found.whom or world.now(lead)
    held = desk.held(world, to) if found.whom else ""
    close = [f"It stays open until your lead answers, or you take it back: `harness desk close {id_}`." for id_ in pending.values()]
    warning = ""
    if kept and not pending:
        out = [f"The hold on {unit} stays with you. There is nothing to send."]
    elif puts_off and desk.state_of(world, world.now(lead)) not in desk.WORKS:
        out = [f"It stands on the ticket of {unit}, and whoever works on that reads it when they go on. It wakes nobody, so there is nothing to send."]
        out += [one.replace("your lead answers, or ", "") for one in close]
    elif asks and not found.whom:
        warning = _IN_TICKET if mine[1].startswith(desk.MADE) else f"This cannot wait. {_nobody(found)} Say it to your user here as well."
        out = [warning, *close]
    elif asks and (found.how not in (who_hears.STEP, who_hears.WAKE) or to in world.queue_held):
        if found.how == who_hears.UNKNOWN:
            why = f"The desk could not confirm delivery ({world.machines.get(to[0]) or found.why})"
        elif to in world.queue_held:
            why = "T3 is holding the recipient's queue. " + (found.why if found.how == who_hears.STEP else "A message cannot wake them")
        else:
            why = found.why
        warning = f"This cannot wait. {why}. Send nothing directly. Say it to your user here as well."
        out = [warning, *close]
    elif asks and held:
        warning = f"This cannot wait, but your lead {held} Say it to your user here as well."
        out = [warning, *close]
    elif asks:
        details = desk.claims(asked, seen, unchecked, different)
        place = unit + desk.NOTE * (given is not None and not naming and not opts.ready)
        line = desk.brings(place, opts.ready, text, desk.short(*mine, place, now), details) if text else ""
        said = [
            f"{unit} {desk.KINDS[kind]}: {what}{f' · until then: {until}' if until else ''} "
            f"(harness desk answer {desk.answer_id(mine, original_lead, kind, id_, now)})"
            for kind, (what, until) in asks.items()
            if (id_ := pending.get(kind))
        ]
        call = desk.message(world, to, " ".join([*said, *([line] if line else [])]))
        out = [f"This cannot wait, so send it now as well: {call}", *close]
    elif not found.whom:
        out = [_IN_TICKET if mine[1].startswith(desk.MADE) else f"It lies on the desk. {_nobody(found)}"]
        if not opts.ready:
            warning = out[0]
    elif not opts.ready and (held or to in world.queue_held or found.how not in (who_hears.STEP, who_hears.WAKE)):
        if found.how == who_hears.UNKNOWN:
            why = world.machines.get(to[0]) or found.why
        elif to in world.queue_held:
            why = "T3 is holding the recipient's queue"
        elif held:
            why = "the recipient is waiting for a person"
        else:
            why = "the recipient's last turn failed"
        warning = f"The report is on the desk. Delivery is unconfirmed ({why}). There is nothing to send."
        out = [warning]
    elif held:
        out = [f"It lies on the desk. Your lead {held}"]
    else:
        out = [
            "It lies on the desk. If your lead rests before reading it, the desk wakes them once. There is nothing to send."
            if opts.ready
            else "It lies on the desk. Your lead reads it at a break. There is nothing to send."
        ]
    if found.whom and found.passed:
        out.append(f"{desk.why_not(found.passed)}, so it goes to whoever leads them.")
    if kept:
        if pending:
            out.append(f"The hold on {unit} stays with you.")
        out.append(f"Lift it with `harness desk close {kept}`.")
    rests = found.how != who_hears.STEP
    answer = {"ok": True, "unit": unit, "lead": None if warning else list(to), "ids": ids, "rests": rests}
    if given:
        answer["names_lead"] = naming is not None
    after = list[str]()
    for tell in READY if opts.ready else ():
        more, lines = tell(state, mine, unit, about, now)
        answer |= more
        if any("reader" in one for one in more.values()) and not asks:
            out = ["It lies on the desk, and that tells your lead what they have to know. Send them nothing."]
        after += lines
    out += after
    if other and not opts.ready:
        out.append(board.OTHER)
    if uncertain:
        answer["warning"] = "The project of a report could not be confirmed. The last known lead stays in place."
        out.append(answer["warning"])
    elif given and text and not naming:
        out.append("Only this report goes there. Your lead stays the same.")
    elif missing and to == lead:
        answer["warning"] = "No subject captain could be confirmed. This stays with your lead. To name your captain, use --to THREAD on a report."
        out.append(answer["warning"])
    if warning:
        answer["warning"] = f"{warning} {answer.get('warning', '')}".rstrip()
    named = f" --unit {shlex.quote(unit)}" if opts.unit else ""
    if opts.ready and tip and noticed and (question := _question(state, tip, people, named, now)):
        answer["people_question"] = question
        out.append(question)
    if opts.ready and not tip and comes:
        out.append("There is no commit here, so what came out before and now was not kept.")
    elif comes:
        out += [added, *cut]
    elif opts.ready and tip and noticed and not _ways(branch, tip):
        out.append(_NOT_SHOWN.format(named))
    return answer, out


_ADDED = "People see what came out before and what comes out now with this change."
_NOT_SHOWN = (
    "This change has a page for people. Without an example it will say “Nobody has shown what is different.” "
    f"Show both results with `harness desk say --before FILE --now FILE{{0}}` ({board.ROWS} rows each, `--before nothing` for something new) "
    'or a screen with `harness ui attach --before`. If you can’t show it, say `harness desk say --before "nothing: WHY"{0}`. '
    "It goes live either way."
)


def _ways(branch: str, tip: str) -> bool:
    with suppress(HarnessError, OSError, ValueError):
        here = Path.cwd()
        start = own_changes.since(here, branch, tip)
        if start and start.commit:
            return bool(parity.read(here, "diff", "--name-only", start.commit, tip, "--", ":/ways/"))
        return bool(parity.read(here, "diff-tree", "--root", "-r", tip, "--", ":/ways/"))
    return False


_IN_TICKET = "Nobody leads this project right now, so it stands in the ticket. The answer of a person there comes into this conversation."


def _nobody(found: who_hears.Hears) -> str:
    why = desk.why_not(found.passed) if found.passed else "Nobody leads you now"
    return f"{why}, and nobody is above them. It stays there until somebody goes on with it or takes over (`harness desk take-over`)."


def _close(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    desk.close(state, desk.world(state, mine[0]), mine, opts.id, now)
    desk.spread(state, now)
    return {"ok": True, "id": opts.id}, ["It is closed."]


def _take(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    taken, lost = desk.take(state, _world(state, mine), mine, opts.units, now)
    desk.spread(state, now)
    names = [threads.one_line(line.unit, 60) for line in taken]
    out = [f"Dealt with: {', '.join(names)}."]
    out += [f"Not on your desk, or not any more: {', '.join(lost)}."] if lost else []
    return {"ok": True, "taken": names, "not_there": lost}, out


def _take_over(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    world, had, known = desk.world(state, mine[0]), set[Address](), True
    old = world.typed(desk.address(opts.at or mine[0], opts.thread))
    if opts.keep is not None:
        choices = desk.reconcile(state, world, mine, old, opts.keep)
        if opts.keep:
            machine, thread = choices[opts.keep]
            head = f"{thread} on {machine} keeps the handover of {old[1]}. Both claims remain recorded."
            return {"ok": True, "kept": choices[opts.keep], "said": head}, [head]
        out = ["Two threads accepted this handover. Nothing changed. Confirm only the authorized recipient."]
        for token, (machine, thread) in choices.items():
            out.append(f"{thread} on {machine} — harness desk take-over {old[1]} --at {old[0]} --keep {token}")
        return {"ok": True, "choices": choices}, out
    if opts.thread == "project":
        name, repos, unread = desk.project_there(mine, now)
        had = desk.leads(state, world, mine, repos, now)
        head = f"You lead all of {name} now. What is about the project as a whole comes to you, and to nobody else."
        if unread:
            head += f" {', '.join(unread)} can't be read, so what is about that alone doesn't come to you yet. Repair it, and say this once more."
    elif opts.thread in desk.PARTS:
        had = desk.leads(state, world, mine, [opts.thread], now)
        head = f"What the harness itself has to say of {desk.PARTS[opts.thread]} comes to you now."
    else:
        known = desk.take_over(state, world, mine, old, now)
        head = f"You lead in the place of {old[1]} now. What its agents say comes to you."
    desk.spread(state, now)
    found, out = _shown(opts, state, mine, now)
    for one in had:
        at = f" --at {one[0]}" if one[0] != mine[0] else ""
        title = world.titles.get(one, ("",))[0] or one[1]
        head += f' Until now that was "{threads.one_line(title, 60)}". Their desk stays theirs, unless you say `harness desk take-over {one[1]}{at}`.'
    if not known:
        head += f" No open thread {old[1]} is known there, so check the ID. If it is settled already, all is well."
    return {**found, "said": head}, [head, *out]


def _mine(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    world = desk.world(state, mine[0])
    if not who_hears.fresh(world):
        raise desk.No(
            "desk_unreadable",
            "T3 cannot say which threads are open here. Nothing was changed.",
        )
    if (heir := world.now(mine)) != mine:
        raise desk.No("desk_heir", desk.heir_of(mine, heir))
    _parents(world)
    if not world.repos.get(mine):
        world.repos[mine], world.known = desk.works_in(Path.cwd()), None
    all_ = leading.found(world, mine, opts.names, opts.but, state=state)
    its = all_.get(leading.OFFERED, [])
    rows = [one._asdict() for one in its]
    if not all_:
        what = (
            f"No open thread that somebody else leads is called {' or '.join(opts.names)}." if opts.names else "No threads to suggest from the last two days."
        )
        return {"ok": True, "threads": [], "yours": False}, [what]

    def called(who: Address | None) -> str:
        gone = "one that is closed by now", 0
        return desk.unit_of(world.titles.get(who, gone)[0]) if who else "nobody"

    if opts.yes and its:
        with desk.writing(state) as db:
            before = desk.leads_now(db, world, mine, [one.who for one in its], now)
        desk.spread(state, now)
        told = ", ".join(f"{called(who)} ({len(names)})" for who, names in before.items())
        out = [f"Yours from now on, {len(its)}: {', '.join(one.called for one in its)}."]
        out += ["You now receive reports, hand-ins, questions and stops, including open work."]
        out += [f"Previous leads get one notice each: {told}."] if told else []
        return {"ok": True, "threads": rows, "yours": True}, out
    out = [
        f"{len(its)} {'thread' if len(its) == 1 else 'threads'} that others lead{'' if opts.names else ' with at least three messages from you in two days'}:"
    ]
    for one in its:
        wrote = f"{one.many} messages, last {desk.clock(one.last)} · " if one.many else ""
        out.append(f"  {one.called} · {wrote}led by {called(one.lead)} · {one.who[1]}")
    for kind, what in (
        (leading.DOUBT, "In doubt, with one or two messages"),
        (leading.LEADS, "Left out, they lead others"),
        (leading.READS, "Left out, readers"),
    ):
        if left := all_.get(kind):
            out.append(f"{what}: {', '.join(one.called for one in left)}.")
    out.append("Nothing has changed yet. Use a title word or ID to select threads, `--but WORD` to exclude some and `--yes` to confirm.")
    others = {key: [one._asdict() for one in group] for key, group in all_.items() if key != leading.OFFERED}
    return {"ok": True, "threads": rows, "yours": False, **others}, out


def _units(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    world = desk.world(state, mine[0])
    project = threads.one_line(opts.project, 80) if opts.project else world.projects.get(mine)
    if not project and (look := threads.look(now)):
        here = Path.cwd()
        fits = [
            (len(root), thread.project)
            for thread in look.threads
            for root in (thread.root, thread.folder)
            if root and (thread.id == mine[1] if mine[1] else here.is_relative_to(root))
        ]
        project = max(fits, default=(0, ""))[1]
    lines = world.units(project or "", None if opts.project else mine)
    rows: list[dict[str, Any]] = []
    out: list[str] = []
    for line in lines:
        over = world.became(line)
        if over and not opts.all:
            continue
        status = over or ("ready" if line.ready else "report")
        rows.append(
            {
                "unit": line.unit,
                "state": status,
                "text": line.text,
                "branch": line.branch,
                "tip": line.tip,
                "when": line.when,
            }
        )
        where = " ".join(filter(None, (line.branch, line.tip))) or "no commit"
        out.append(f"{line.unit} · {status} · {line.text} · {where} · {since(now - line.when)} ago")
    hidden = len(lines) - len(rows)
    title = project or "This folder"
    out.insert(0, f"{title} · {len(rows)} {'unit' if len(rows) == 1 else 'units'}")
    warnings = list(filter(None, [world.trouble, *world.blind]))
    out += warnings
    if hidden:
        out.append(f"Over: {hidden}. They are live, dealt with, stopped, or read and nobody is at them. `--all` shows them too.")
    return {
        "ok": True,
        "project": title,
        "units": rows,
        "hidden": hidden,
        "warnings": warnings,
    }, out


def _shown(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    if not mine[1]:
        return _for_a_person(state, mine, now)
    with suppress(*core.broken()):
        core.look(state, mine, now)
    world = desk.world(state, mine[0])
    lines, asks = world.of(mine)
    my_lines, my_asks = world.said_by(mine)
    notes = core.on_desk(state, world, [*lines, *my_lines], now)
    out = [*dict.fromkeys(desk.together(world, asks, now).values())]
    shows = board.for_people(state, world)
    for line in lines:
        out.append(desk.shown(line, now, notes.get(line.key, "")))
        out += board.beside(shows.get(_handed_in(line)))
    if out:
        out = [f"On your desk: {len(asks)} open, {len(lines)} lines", *out]
    new = [line for line in (x.notice for x in lines) if not world.read(line, mine)]
    desk.seen(state, mine, new, [x for x in asks if not world.read(x, mine)], now)
    if not opts.json:
        out += desk.who_joins(state, world, mine, lines, now)
    if (heir := world.now(mine)) != mine:
        out.append(desk.heir_of(mine, heir))
    my_asks = [ask for ask in my_asks if world.open(ask)]
    holds = {ask.id for ask in my_asks if ask.kind == desk.DONT and who_hears.captain_hold(world, mine, ask.lead)}
    if my_asks or my_lines:
        out += ["From you:" if holds else "What your lead has from you:"]
    for ask in my_asks:
        to = world.now(ask.lead) if ask.id in holds else None
        read = "read" if world.read(ask, to) else "not read yet"
        out.append(f"{desk.asked(world, ask, now, answers=False)} · {read} · {ask.id}")
    for line in my_lines:
        read = "read" if world.read(line.notice) else "not read yet"
        read = world.became(line) or read
        out.append(f"{desk.shown(line, now, notes.get(line.key, ''))} · {read}")
    out += filter(None, [world.trouble, *world.blind])
    out = out or ["Nothing lies on your desk, and nothing of yours is open."]
    out += filter(None, [whole := who_hears.says(world, mine)])
    if opts.action is None and not opts.json:
        out += _subjects(state, world, mine, asks)
        out += _handover(state, world, mine, out, [*asks, *my_asks])
    found = {
        "ok": True,
        "leads": whole,
        "asks": [ask._asdict() for ask in asks],
        "lines": [{**line._asdict(), "key": line.key, "read": notes.get(line.key, "")} for line in lines],
        "mine": {
            "asks": [ask._asdict() for ask in my_asks],
            "lines": [line._asdict() for line in my_lines],
        },
    }
    return found, out


def _subjects(state: Path, world: desk.World, mine: Address, asks: Sequence[desk.Ask]) -> list[str]:
    repos = set(world.repos.get(mine, ()))
    if not repos or world.now(mine) != mine or not who_hears.subjects(world, mine, repos):
        return []
    try:
        return _summary(state, world, mine, repos, asks)
    except (*core.broken(), OverflowError):
        return ["Subject reports incomplete. The desk could not confirm the current records."]


def _before_recovery(prior: live.Run, settled: live.Run, positions: Mapping[str, int]) -> bool:
    from harness_core import live

    if prior.places != settled.was or prior.new != settled.old:
        return False
    if not prior.seen_at:
        return set(prior.places.values()) == {prior.old, prior.new}
    current = {name for name, tip in prior.places.items() if tip == prior.new}
    behind = prior.places.keys() - current
    return (
        live._completed(prior)  # pyright: ignore[reportPrivateUsage]
        and settled.previous == prior.batch
        and settled.policy == prior.policy
        and not prior.away
        and not prior.missed
        and behind == set(prior.outstanding) == set(prior.diverged)
        and current == set(prior.had) == prior.was.keys() == prior.installations.keys()
        and set(prior.was.values()) == {prior.old}
        and all(live._installed(prior, name) == prior.new for name in current)  # pyright: ignore[reportPrivateUsage]
        and all(prior.installations[name][1] == settled.installations[name][1] for name in current)
        and positions.get(prior.old, -1) > positions.get(prior.new, len(positions))
        and all(positions.get(prior.places[name], -1) > positions[prior.old] for name in behind)
    )


def _after_interruption(history: Sequence[live.Run], first: int, start: float, positions: Mapping[str, int]) -> int | None:
    from harness_core import live

    boundary = next((i for i in range(len(history) - 1, first - 1, -1) if len(set(history[i].was.values())) > 1), None)
    if boundary is None or boundary == 0 or boundary + 1 == len(history):
        return None
    prior, settled = history[boundary - 1], history[boundary]
    if (
        prior.state != live.LIVE
        or settled.new != history[boundary + 1].old
        or not 0 < prior.at <= prior.ended < settled.seen_at
        or not start <= settled.seen_at <= settled.ended < history[boundary + 1].seen_at
        or positions.get(settled.old, -1) <= positions.get(settled.new, len(positions))
        or settled.away
        or settled.outstanding
        or settled.diverged
        or settled.missed
    ):
        return None
    places = settled.was.keys()
    batches = {run.batch for run in history[:boundary]}
    ids = set[str]()
    for run in history[boundary:]:
        if (
            not live._completed(run)  # pyright: ignore[reportPrivateUsage]
            or not run.id
            or run.id in ids
            or run.batch in batches
            or run.places.keys() != places
            or run.was.keys() != places
            or set(run.had) != places
            or run.installations.keys() != places
            or set(run.places.values()) != {run.new}
            or any(live._installed(run, name) != run.new for name in places)  # pyright: ignore[reportPrivateUsage]
        ):
            return None
        batches.add(run.batch)
        ids.add(run.id)
    return boundary + 1 if _before_recovery(prior, settled, positions) else None


def _released_today(state: Path, repo: str, root: Path, start: float, now: float) -> tuple[dict[str, float], set[float]]:
    from harness_core import change_page, files, live, older_git, running, wish_to_live

    native, _ = change_page.histories(paths.resolve(state_dir=str(state)), root, repo)
    saved = cast(dict[str, Any], files.read_state(native))
    history = [live.Run(**row) for row in saved.get("runs", ())]
    first = next((i for i, run in enumerate(history) if run.seen_at >= start), None)
    if first is None or parity.history_cut(root):
        return {}, set()
    if first and history[first - 1].state == live.LIVE:
        prior = history[first - 1]
        if prior.new != history[first].old:
            return {}, set()
        if not prior.seen_at:
            first -= 1
    head = older_git.version(root)
    before = history[first].old
    if not head.tip or not older_git.COMMIT.fullmatch(before):
        return {}, set()
    path = parity.read(root, "rev-list", "--first-parent", "--parents", "--exclude-first-parent-only", head.tip, "^" + before, "--")
    positions: dict[str, int] = {}
    expected = head.tip
    for index, row in enumerate(path.decode().splitlines()):
        oid, *parents = row.split()
        if oid != expected or not parents:
            return {}, set()
        positions[oid], expected = index, parents[0]
    if expected != before:
        return {}, set()
    positions[before] = len(positions)

    def verified(rows: Sequence[live.Run]) -> bool:
        versions = ((rows[0].old, 0.0), *((row.new, row.seen_at) for row in rows))
        runs = running.Runs(root, head.tip, head.ref, sees=True, versions=versions, at=max(row.ended for row in rows))
        return bool(desk._releases(rows, runs, positions, now))  # pyright: ignore[reportPrivateUsage]

    ends = set[float]()
    if not verified(history[first:]):
        recovered = _after_interruption(history, first, start, positions)
        if recovered is None or not verified(history[recovered:]):
            return {}, set()
        first = recovered
        ends = {run.ended for run in history[first:]}
    versions = [(run.new, run.seen_at) for run in history[first:]]
    earlier = set[str]()
    for run in history[:first]:
        earlier.add(run.old)
        earlier.update(run.was.values(), run.places.values())
        earlier.update(live._installed(run, name) for name in run.installations)  # pyright: ignore[reportPrivateUsage]
        if run.state in (live.LIVE, live.BACK) or run.seen_at or run.had:
            earlier.add(run.new)
    if any(len(tip) != len(head.tip) or not older_git.COMMIT.fullmatch(tip) for tip in earlier):
        return {}, set()
    commits = own_changes.commits(root, [history[-1].new], [history[first].old], before=earlier)
    published = wish_to_live.first_live(versions, commits)
    return {tip: at for tip, (_, at) in published.items()}, ends


def _summary(state: Path, world: desk.World, mine: Address, repos: set[str], asks: Sequence[desk.Ask]) -> list[str]:
    from harness_core import older
    from harness_core.work_graph import _Reporting  # pyright: ignore[reportPrivateUsage]

    now = world.at
    zone = desk_words.zone()
    today = datetime.fromtimestamp(now, UTC).astimezone(zone)
    start = datetime.combine(today.date(), datetime.min.time(), zone).timestamp()
    partial = bool(world.blind or world.unseen or world.lost or world.unread or world.listed_before_silence or any(world.machines.values()))
    try:
        reads = core.known(state, world, now, {x.tip for x in world.newest.values() if x.ready and x.tip})
    except core.broken():
        reads, partial = core.Known(world), True
    desk_view = world
    if mine[0] == world.here and world.states.get(mine) == threads.RUNNING and mine in world.queue_held:
        desk_view = replace(world, queue_held=world.queue_held - {mine})
    team = _Reporting(desk_view, repos, reads)
    if team.lead != mine:
        return []
    people = {who for who, places in team.places.items() if places and places <= repos}
    local = desk_words.places_of([name for here, name in people if here == world.here], desk.HOOK_S)
    own = local.get(mine[1])
    if not own or own.child or own.gone or not own.project or not own.folder or not Path.cwd().is_relative_to(Path(own.folder).resolve()):
        return []
    people = {
        who for who in people if who[0] != world.here or ((place := local.get(who[1])) and place.project == own.project and not place.child and not place.left)
    }
    subjects = {who: name for who, name in team.subjects.items() if who in people and (who[0] != world.here or not local[who[1]].gone)}
    if not subjects:
        return []
    partial |= len(subjects) != len(team.subjects)
    submissions: dict[Address, dict[str, int]] = {who: {} for who in subjects}
    submitted = defaultdict[tuple[Address, str], set[str]](set)
    updates = defaultdict[tuple[Address, str], dict[str, int]](dict)
    waiting: dict[Address, Counter[str]] = {who: Counter() for who in subjects}
    builds, handed, reviewing, released = range(4)
    roots: dict[str, Path] | None = None
    releases: dict[str, tuple[dict[str, float], set[float]]] = {}
    changes = defaultdict[Address, list[desk.Assignment]](list)
    for word in sorted(world.words):
        changes[threads.follow(world.moves, word.writer)].append(word)

    def captain(who: Address, at: float) -> Address | None:
        if who not in people or who in team.unclear:
            return None
        if who in subjects and at == now:
            return who
        if orders := changes.get(who):
            index = bisect_right(orders, at, key=lambda order: order.when)
            by = orders[index - 1].lead if index else orders[0].previous
            if index < len(orders) and by != orders[index].previous:
                return None
        else:
            by = who_hears.started_by(world, who)
        if at == now and by != who_hears.leads(world, who):
            return None
        if who in subjects:
            return who if by == mine else None
        return by if by in subjects and not team.places[by].isdisjoint(team.places[who]) else None

    for (who, unit), line in world.newest.items():
        if who not in people or line.note or world.dropped(line) or line.sender != who or who == mine or who[1].startswith((desk.NOTICED, core.OURS)):
            continue
        at, kind = now, builds
        mark = world.mark(line.key)
        if line.ready and line.tip and mark.said == desk.LIVE and mark.over == line.at:
            repo = desk.repo_of(world, line)
            if 0 < mark.seen < start or 0 < mark.first < start:
                continue
            original = line.original or line.lead
            sent_to = mine if who in subjects else captain(who, line.said)
            if repo not in team.places[who] or (who, unit, line.said) in team.disputed or original != sent_to:
                partial = True
                continue
            if repo not in releases:
                releases[repo] = {}, set()
                with suppress(*core.broken(), AttributeError):
                    if roots is None:
                        roots = older.repositories(state)
                    if repo in roots:
                        releases[repo] = _released_today(state, repo, roots[repo], start, now)
            times, ends = releases[repo]
            if ends:
                partial = True
                made = world.mark(desk._itself(line))  # pyright: ignore[reportPrivateUsage]
                if mark.seen not in ends or made.seen <= made.over or made.seen + (line.when - line.at) != line.said:
                    continue
                if who in subjects and captain(who, line.said) != who:
                    continue
            at = times.get(line.tip, 0.0)
            if not (0 < line.said <= line.when <= at <= mark.seen <= mark.first <= now and at >= start):
                partial = True
                continue
            kind = released
        elif world.dealt(line):
            continue
        elif who not in team.current or (who[0] == world.here and local[who[1]].gone) or not 0 <= now - line.updated <= who_hears.OLD_S:
            partial = True
            continue
        elif line.ready:
            read = team.direct(who, unit, line.tip, line)
            kind = reviewing if read and read.state == core.OPEN and read.began and team.reader(line, read) in people else handed
            if kind == handed and read and read.state == core.OPEN and read.began:
                partial = True
        owner = captain(who, at)
        if not owner:
            partial |= kind == released or who in team.unclear
        elif line.ready and line.tip:
            submitted[owner, unit].add(line.ticket)
            hands = submissions[owner]
            hands[line.tip] = max(hands.get(line.tip, handed), kind)
        else:
            reports = updates[owner, unit]
            reports[line.ticket] = max(reports.get(line.ticket, builds), kind)
    totals = {owner: Counter(hands.values()) for owner, hands in submissions.items()}
    for (owner, unit), reports in updates.items():
        tickets = submitted[owner, unit]
        for ticket, kind in reports.items():
            if ticket in tickets or (not ticket and (tickets or len(reports) > 1)):
                continue
            totals[owner][kind] += 1
    for ask in asks:
        if ask.kind not in (desk.RESTS, desk.WENT) and (owner := captain(threads.follow(world.moves, ask.sender), now)):
            waiting[owner][ask.kind] += 1

    out = [f"Subject reports · {today:%d %b %Z} · confirmed records only" + (" · stale or incomplete" if partial else "")]
    labels = {desk.WORD: "to answer", desk.DONT: "on hold", desk.STUCK: "stuck"}
    for who, name in sorted(subjects.items(), key=lambda pair: (pair[1].casefold(), pair[0])):
        counts = totals[who]
        work = [f"{counts[k]} {label}" for k, label in enumerate(("in progress", "handed in", "in review", "live today")) if counts[k]]
        if len(work) > 1:
            work.insert(0, f"{counts.total()} pieces")
        needs = [f"{n} {labels.get(k, 'to check')}" for k, n in waiting[who].items()]
        attention = "For you · " + ", ".join(needs) if needs else "no requests seen"
        out.append(f"{threads.one_line(name)} · {', '.join(work) or 'no recent work reported'} · {attention}")
    return out


def _handover(state: Path, world: desk.World, mine: Address, shown: list[str], asks: list[desk.Ask]) -> list[str]:
    repos = world.repos.get(mine)
    if not repos or world.now(mine) != mine or mine not in world.states or mine in world.children or mine in world.done or mine in world.moving:
        return []
    lead = world.now(who_hears.belongs(world, repos))
    project = world.projects.get(mine) or "project unknown"
    if lead == mine and all(world.now((desk.PART, repo)) == mine for repo in repos):
        scope = f"Project lead · {project}"
    elif subject := who_hears.subjects(world, lead, repos).get(mine):
        scope = f"Captain · {subject} · {project}"
    else:
        role, _, rest = world.titles.get(mine, ("", 0))[0].partition(" · ")
        if role.casefold() != "captain" or not (subject := who_hears.subject_name(rest)) or subject.endswith("…"):
            return []
        parent = who_hears.leads(world, mine)
        if not parent or not desk.is_thread(parent) or parent[0] == world.here or parent in world.rested or parent in world.done or parent in world.moving:
            return []
        parts = {(desk.PART, repo) for repo in repos}
        owners = {world.now(part) for part in parts}
        if any(owner != parent for owner in owners - parts):
            return []
        if parent in world.states and (owners == {parent} or not who_hears.together(world, parent, mine)):
            return []

        assignments = {(threads.follow(world.moves, word.writer), world.now(word.lead)) for word in world.words}

        def direct(who: Address, owner: Address) -> bool:
            if who_hears.leads(world, who) != owner:
                return False
            return (who, owner) in assignments or world.now(who_hears.started_by(world, who) or desk.NOBODY) == owner

        if not direct(mine, parent) or not any(
            direct(who, mine) and who_hears.together(world, who, mine)
            for who in world.states
            if who not in world.children and who not in world.done and who not in world.moving and world.now(who) == who
        ):
            return []
        scope = f"Captain · {subject} · {project} · remote project lead unconfirmed, desk may be incomplete"

    from harness_core import packet, starts

    tip = ""
    with suppress(HarnessError, OSError):
        tip = parity.read(Path.cwd(), "rev-parse", "HEAD").decode().strip()
    room = packet.room(mine[1])
    decisions = sum(ask.kind == desk.WORD for ask in asks)
    holds = sum(ask.kind in (desk.DONT, desk.STOPPED) for ask in asks)
    stops = "review stops unknown"
    with suppress(*core.broken()):
        reviews = core.known(state, world, world.at)
        stopped = set(reviews.dropped_by(mine))
        if world.halted:
            stopped.update(one.unit for one in (*world.newest.values(), *world.asks) if world.dropped(one) and world.on(one, mine))
        stops = f"stopped units {len(stopped)}"
        if reviews.stopped(mine, ""):
            stops += ", new reviews stopped"
    work = f"Open decisions {decisions} · holds {holds} · {stops}"
    if room.queued is None:
        work += " · T3 queue, requests, native children and background tasks unknown"
    else:
        work += f" · queued turns {room.queued} · pending requests {room.pending} · T3 children active or delivery unconfirmed {room.children}"
        if room.background != 0:
            work += f" · background tasks {room.background or 'unknown'}"
    if mine in world.queue_held:
        work += " · queue held"
    if world.trouble or world.blind or world.unread or world.lost or world.machines.get(mine[0]) or world.listed_before_silence:
        work += " · desk may be incomplete"

    context = "Remaining context unknown" + (" (stale T3 data)" if room.source == "stale" else "")
    if room.used is not None and room.limit is not None:
        context = f"T3 {room.source} · {room.used:,} of {room.limit:,} tokens used · {room.limit - room.used:,} left"
    letters = sum(map(len, shown)) + len(shown) - 1
    rate = starts.LETTERS.get("claude" if room.driver == "claudeAgent" else room.driver)
    estimate = f"estimated {round(letters / rate):,} tokens at {rate:g} characters/token" if rate else "tokens unknown"
    return [
        f"Handover between pieces · {scope} · checkout HEAD {tip or 'unknown'}",
        f"{context} vs. {estimate} to reread the desk above ({letters:,} characters). Restart, lookup and rework costs unknown.",
        work,
        "After urgent replies, weigh the next piece against that room. If handing over, keep one page of owner requests, commitments, decisions, stops, work, results and gaps. "
        "Check native child results here and name who checks late ones. Confirm the successor accepts the same scope and revision.",
    ]


def _handed_in(line: desk.Line) -> tuple[Address, str, str]:
    return line.sender, line.unit, line.tip[: board.SHORT] if line.ready else ""


def _world(state: Path, mine: Address) -> desk.World:
    world = desk.world(state, mine[0])
    if not mine[1]:
        who_hears.fresh(world)
    return world


def _for_a_person(state: Path, mine: Address, now: float) -> Said:
    world = _world(state, mine)
    lines, asks = world.of(mine)
    out = [*dict.fromkeys(desk.together(world, asks, now).values())]
    shows = board.for_people(state, world)
    for line in lines:
        out += [desk.shown(line, now), *board.beside(shows.get(_handed_in(line)))]
    if out:
        out = [f"What no lead hears of: {len(asks)} open, {len(lines)} lines", *out]
    out += filter(None, [world.trouble, *world.blind])
    found = {
        "ok": True,
        "asks": [ask._asdict() for ask in asks],
        "lines": [line._asdict() for line in lines],
    }
    out = out or ["Each thread that said something has a lead who hears it."]
    return found | {"leads": (led := who_hears.all_led(world))}, [*out, *led]


def _answer(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    world = _world(state, mine)
    try:
        text = desk.clean(opts.text, "the answer")
    except desk.No as exc:
        if exc.code != "desk_too_long":
            raise
        ask = desk.open_ask(world, mine, opts.id)
        to = world.now(ask.sender)
        if held := desk.held(world, to):
            rest = f"The rest waits as well: {ask.unit} {held}"
        else:
            rest = f"The rest goes to them in a message: {desk.message(world, to, '...')}"
        raise desk.No(exc.code, f"{exc.said} {rest}") from exc
    ask = desk.answer(state, world, mine, opts.id, text, now)
    to = world.now(ask.sender)
    desk.spread(state, now)
    if ask.sender[1].startswith(desk.OF_TICKETS):
        out = "The program that writes the tickets reads it within a minute, and what follows from it happens by itself. There is nothing to send."
    elif desk.ours(ask):
        out = "The harness has said that itself. It says it again only if something about it changes."
    else:
        out = desk.answer_comes(world, ask, text)
    return {"ok": True, "id": ask.id, "to": list(to)}, [out]


def _go_on(opts: argparse.Namespace, state: Path, mine: Address, now: float) -> Said:
    whose = {name.lower(): (instance, name) for instance, name in goes_on.NAMES.items()}
    instance, name = whose[opts.with_]
    asks, not_ = desk.go_on(state, _world(state, mine), mine, opts.ids, instance, now)
    desk.spread(state, now)
    units = ", ".join(dict.fromkeys(ask.unit for ask in asks))
    out = f"{units}: from their own machine, at most {goes_on.MOST} in a minute, with {name}. If it has no room, or a conversation holds something like a secret, your desk says so."
    again = [f"{ask.unit} could not when that was said before: {ask.text}." for ask in asks if f"{goes_on.SAID}{name}," in ask.text]
    return {"ok": True, "ids": [ask.id for ask in asks], "with": instance}, [out, *again, *(f"Not {one}" for one in not_)]


def _anybody() -> Address:
    if os.environ.get("T3CODE_THREAD_ID") or not (here := threads.machine()):
        return desk.me()
    return here, ""


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness desk",
        allow_abbrev=False,
        description="One line for each unit on the desk of its lead, and what cannot wait.",
        epilog=_ABOUT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cli.add_argument("--json", action="store_true")
    sub = cli.add_subparsers(dest="action")
    say = sub.add_parser(
        "say", allow_abbrev=False, help="tell your lead what holds", usage=_SAY, epilog=f"Every other text has at most {desk.LETTERS} letters."
    )
    say.add_argument("text", nargs="?", default="", help="what holds now, in one sentence")
    say.add_argument(
        "--ready",
        action="store_true",
        help="From the folder containing your repositories, hand in your commits once. If several have work, each repository name follows the unit. "
        "Uncommitted changes stay out. If ownership is unclear, run this inside the repository you changed. "
        "Start the commit title with the ticket key to put the hand-in and review on that ticket.",
    )
    say.add_argument("--unit", default="", help=f"if not the name of this thread (at most {_UNIT} letters)")
    for name, what in _CLAIMS.items():
        also = ("--unchecked",) if name == "not_done" else ()
        hint = f"{what} (at most {_MOST[name]})"
        if name == "people":
            hint += ". After a requested repair, `--ready --people nothing` keeps the title and `--people nothing` alone clears it."
        say.add_argument(f"--{name.replace('_', '-')}", *also, default="", metavar="SENTENCE", help=hint)
    say.add_argument(
        "--before",
        default="",
        metavar="FILE",
        help=f"what came out before your change: a file with at most {board.ROWS} rows, or '{board.NOTHING}'. With --now, or use 'nothing: WHY' without --now if you can't show it",
    )
    say.add_argument("--now", default="", metavar="FILE", help="what comes out now")
    say.add_argument("--file", default="", metavar="PATH", help=f"where more stands (at most {_FILES})")
    say.add_argument("--word", default="", metavar="QUESTION", help="you need your lead's word. With --until-then")
    say.add_argument("--until-then", default="", metavar="WHAT_I_DO")
    say.add_argument("--stuck", default="", metavar="WHY", help="you can't go on")
    say.add_argument("--dont", default="", metavar="WHAT", help="it must not happen yet, or is wrong")
    say.add_argument(
        "--to",
        default="",
        metavar="THREAD",
        help="Name your lead with a report. A question, warning, note to a writer or unconfirmed project match addresses only that recipient.",
    )
    say.add_argument("--at", default="", metavar="MACHINE", help="its name or environment ID")
    close = sub.add_parser("close", allow_abbrev=False, help="take something back")
    close.add_argument("id")
    answer = sub.add_parser("answer", allow_abbrev=False, help="answer an agent")
    answer.add_argument("id")
    answer.add_argument("text")
    go_on = sub.add_parser("let-go-on", allow_abbrev=False, help="stopped threads go on with another provider")
    go_on.add_argument("ids", nargs="+", metavar="ID")
    go_on.add_argument("--with", dest="with_", required=True, choices=[name.lower() for name in goes_on.NAMES.values()])
    take = sub.add_parser("take", allow_abbrev=False, help="a line is dealt with")
    take.add_argument("units", nargs="+", metavar="UNIT")
    over = sub.add_parser("take-over", allow_abbrev=False, help="lead in the place of another thread")
    over.add_argument("thread", metavar="THREAD")
    over.add_argument("--at", default="", metavar="MACHINE", help="its name or environment ID")
    over.add_argument(
        "--keep", nargs="?", const="", metavar="CHOICE", help="as project lead, inspect competing captain handovers or confirm the exact choice shown"
    )
    yours = sub.add_parser("mine", allow_abbrev=False, help="preview eligible writers here, or name specific writers by ID")
    yours.add_argument(
        "names",
        nargs="*",
        metavar="WORD",
        help="title word in this project or repository, or an exact writer ID or link across projects. Excludes readers, leads and owner conversations",
    )
    yours.add_argument("--but", action="append", default=[], metavar="WORD", help="not these")
    yours.add_argument(
        "--yes",
        action="store_true",
        help="apply this selection now. Without names, take suggested writers only",
    )
    units = sub.add_parser(
        "units",
        allow_abbrev=False,
        help="the latest state of each unit of a project, across all desks",
    )
    units.add_argument(
        "project",
        nargs="?",
        metavar="PROJECT",
        help="project name, by default this thread's or folder's",
    )
    units.add_argument(
        "--all",
        action="store_true",
        help="also what is over, and what became of it",
    )
    for one in (say, close, answer, go_on, take, over, yours, units):
        one.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    does: dict[str | None, Does] = {
        **{None: _shown, "say": _say, "close": _close, "units": _units},
        **{
            "answer": _answer,
            "take": _take,
            "take-over": _take_over,
            "mine": _mine,
            "let-go-on": _go_on,
        },
    }
    for add in MORE:
        does.update(add(sub))
    opts = cli.parse_args(argv)
    state, now = paths.resolve().state, time.time()
    result: dict[str, Any]
    try:
        anybody = opts.action in (
            None,
            "units",
            "answer",
            "let-go-on",
            "take",
            *readings.ANYBODY,
            *graph.ANYBODY,
        )
        mine = _anybody() if anybody else desk.me()
        try:
            result, out = does[opts.action](opts, state, mine, now)
        finally:
            if opts.action == "say" and opts.ready:
                ready_hand.forget(state, mine, now)
    except desk.No as exc:
        result, out = {"ok": False, "code": exc.code, "message": exc.said}, [exc.said]
        if exc.code in ("desk_no_line", "desk_not_open", "desk_not_yours"):
            names = opts.units if opts.action == "take" else getattr(opts, "ids", None) or [opts.id]
            out += in_hand.beside(state, names, Path.cwd(), now)
            result["is"] = out[1:]
    except (OSError, sqlite3.Error, HarnessError) as exc:
        name = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        said = f"The desk can't be read or written right now ({name}). Write to your lead with `t3_thread_send`."
        result, out = {"ok": False, "code": "desk_unavailable", "message": said}, [said]
    print(json.dumps(result) if opts.json else "\n".join(out))
    return 0 if result["ok"] else 3
