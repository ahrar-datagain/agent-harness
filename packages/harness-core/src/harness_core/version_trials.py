"""Find out which versions work here, and say what that means now.

A look asks T3's lists and our own runs about every version of the lines we have to do with,
and writes only the two facts that differ from the record (`line_versions`). It decides
nothing about who gets what. Whoever speaks for a person looks first, in the same transaction.

Our runs are read in before the lock and are never locked. So a judgment can be corrected
while another session looks at it. Whoever corrects one looks again right after that.
"""

import hashlib
import sqlite3
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from math import inf
from typing import Any, Final, NamedTuple

from harness_core import actor, line_versions, selection, version_evidence
from harness_core.catalog import Catalog, Listed, is_newer, newest_first, newest_of
from harness_core.errors import HarnessError
from harness_core.line_versions import (
    PEOPLE,
    Fact,
    Key,
    Line,
    Record,
    Version,
    Word,
)
from harness_core.version_evidence import Evidence, Of, Proof, Target

WEEK: Final = 7 * 86400  # how long something is told, and how long a note quiets it
# Another session is writing, or this one may not. What is due stays due.
_NOT_NOW: Final = ("line_versions_readonly", "line_versions_busy")


class Plan(NamedTuple):
    lines: set[Key]  # those that somebody asks for
    hours: float  # how long a version is on trial at least
    kinds: frozenset[str] = frozenset()  # the work that the newest one on trial gets


def _plan(snapshot: Catalog) -> Plan:
    from harness_core import roster_advice

    policy = roster_advice.Advice(snapshot).policy
    named = (
        s.partition("/") for order in policy.orders.values() for s in order["lines"]
    )
    lines = {(i, snapshot.line_of(i, name)) for i, _, name in named}
    return Plan(lines, policy.trial_hours, policy.trial)


class Change(NamedTuple):
    """One thing that a look found out."""

    key: Key
    model: str
    what: str  # listed, passed or failed, or that one of these counts no longer
    why: str = ""


@dataclass
class Look:
    """What one look found, beside what stands on the disk."""

    snapshot: Catalog
    record: Record
    plan: Plan
    then: Record  # the record with what was found
    changes: list[Change] = field(default_factory=list[Change])  # written by this look
    # Why nothing is judged now. A person's word still counts.
    stopped: dict[str, Any] | None = None
    evidence: dict[Of, Evidence] = field(default_factory=dict[Of, Evidence])
    older: bool = False  # there are runs from before a record that began this week

    @property
    def due(self) -> list[Change]:
        """What was found and does not stand there yet. What T3 lists is no finding."""
        return changes(self.record, self.then)

    def of(self, key: Key, model: str) -> Evidence:
        return self.evidence.get((key[0], model)) or Evidence()

    def lines(self) -> list[tuple[Key, Line]]:
        """The lines that are spoken of."""
        return [x for x in sorted(self.record.lines.items()) if x[0] in self.plan.lines]

    def command(self, key: Key, word: str, model: str) -> str:
        """A command that works now, with the least word it takes, or an empty text."""
        line, listed = self.record.line(key), self.snapshot.listed(*key)
        target = f"{key[0]}/{key[1] if word == 'release' else model}"
        for by in PEOPLE if line_versions.may_write() else ():
            if not line.refusal(listed, word, model, by):
                return f"harness roster {word} {target} --by {by} --reason WHY"
        return ""


def changes(was: Record, then: Record) -> list[Change]:
    found: list[Change] = []
    for key, line in sorted(then.lines.items()):
        for model, v in sorted(line.versions.items()):
            before = was.line(key).versions.get(model)
            if before is None:
                found.append(Change(key, model, "listed"))
            for what, old, new in (
                ("passed", before and before.passed, v.passed),
                ("failed", before and before.failed, v.failed),
            ):
                if new and new != old:
                    found.append(Change(key, model, what, new.why))
                elif old and not new:
                    found.append(Change(key, model, f"not {what}", "corrected"))
    return found


# --- one look -------------------------------------------------------------------------


def missing(v: Version, of: Evidence, hours: float) -> list[str]:
    """What a version still lacks to pass its trial. Only this knows the conditions."""
    age = line_versions.now().timestamp() - v.begun
    checks = {
        "full_day": age >= hours * 3600,
        "finished_run": of.finished,
        "clean_hand_in": of.clean,
    }
    return [name for name, met in checks.items() if not met]


def _judged(
    instance: str,
    line: Line,
    listed: Listed | None,
    found: Mapping[Of, Evidence],
    fallen: Collection[tuple[str, str, Proof]],
    hours: float,
) -> Line:
    """What our runs show of each version. Nobody is spared but what a person left."""
    now, names = line_versions.now().timestamp(), line.names(listed)
    versions = dict(line.versions)
    asked = [m for m in versions if m not in line.left]

    def stands(m: str, fact: Fact | None) -> Fact | None:
        falls = fact and any((instance, m, run) in fallen for run in fact.runs)
        return None if falls else fact

    for m, v in versions.items():
        offered = "no" if m not in names else "old" if names[m] else "yes"
        versions[m] = v = replace(v, offered=offered)
        if m in asked:
            passed, failed = stands(m, v.passed), stands(m, v.failed)
            versions[m] = replace(v, passed=passed, failed=failed)
    had = any(v.passed for v in versions.values())
    for m in asked:
        v, runs = versions[m], found.get((instance, m)) or Evidence()
        passed, failed = v.passed, v.failed
        if not passed and not missing(v, runs, hours):
            shown = (runs.finished or "", "finished"), (runs.clean or "", "clean")
            passed = Fact(now, "trial", shown)
        if not passed and not had and runs.worked:
            # Nothing better is known of this line, so there is nothing to protect.
            passed = Fact(now, "worked_here", ((runs.worked, "finished"),))
        if not failed and runs.bad:
            failed = Fact(now, *runs.bad)
        versions[m] = replace(v, passed=passed, failed=failed)
    # The places of those that are new here: first what is older than one that passed, then
    # what nobody has tried anywhere, and of each the newest first.
    best = newest_of(m for m, v in versions.items() if v.passed)
    new = newest_first(m for m, v in versions.items() if not v.place)
    new.sort(key=lambda m: best is not None and is_newer(m, best))
    last = max((v.place for v in versions.values()), default=0)
    for place, m in enumerate(new, last + 1):
        versions[m] = replace(versions[m], place=place)
    return Line(versions, line.words)


def _judge(
    record: Record,
    keys: Iterable[Key],
    snapshot: Catalog,
    db: sqlite3.Connection | None,
    hours: float,
) -> tuple[Record, dict[Of, Evidence]]:
    """These lines as they should be, from one reading of our runs, or without one."""
    now = line_versions.now().timestamp()
    lists = {key: snapshot.listed(*key) for key in keys}
    lines: dict[Key, Line] = {}
    for key, listed in lists.items():
        line = record.line(key)
        # A first sight that lies in the future is one of now. Nothing else is ever moved.
        new = dict.fromkeys(line.names(listed), Version(begun=now))
        known = {
            m: replace(v, begun=min(v.begun, now)) for m, v in line.versions.items()
        }
        lines[key] = Line(new | known, line.words)
    found: dict[Of, Evidence] = {}
    fallen: set[tuple[str, str, Proof]] = set()
    if db:
        rows = [
            (key[0], m, v)
            for key, line in lines.items()
            for m, v in line.versions.items()
            if m not in line.left
        ]
        facts = [(i, m, f) for i, m, v in rows for f in (v.passed, v.failed) if f]
        taken = [(i, m, run) for i, m, fact in facts for run in fact.runs]
        fallen = version_evidence.fallen(db, taken)
        targets = [Target(i, m, v.begun, v.forgiven, now) for i, m, v in rows]
        found = version_evidence.read(db, targets)
    judged = {
        key: _judged(key[0], line, lists[key], found, fallen, hours)
        for key, line in lines.items()
        if line.versions
    }
    return replace(record, lines={**record.lines, **judged}), found


def _look(
    record: Record, snapshot: Catalog, plan: Plan, failed: str | None, wait: float
) -> Look:
    look = Look(snapshot, record, plan, record)
    if record.broken:
        look.stopped = {"code": "record"}
        return look
    try:
        with selection.store(wait=wait) as db:
            plan.lines.update(version_evidence.asked(db, snapshot.models()))
            if failed:
                look.stopped = {"code": "sync_failed", "error": failed}
            else:
                look.stopped = selection.stopped(db)
            if look.stopped is None:
                keys = plan.lines | record.lines.keys()
                look.then, look.evidence = _judge(
                    record, keys, snapshot, db, plan.hours
                )
                _add_for_texts(look, db)
    except (HarnessError, sqlite3.Error) as exc:
        code = getattr(exc, "code", "selection_unreadable")
        # What was found until then is half of it, so nothing of that is due.
        look = Look(snapshot, record, plan, record)
        codes = {"selection_missing": "no_sync", "selection_locked": "busy"}
        look.stopped = {"code": codes.get(code, "unreadable"), "error": code}
    return look


def _add_for_texts(look: Look, db: sqlite3.Connection) -> None:
    """What nobody decides by."""
    now = line_versions.now().timestamp()
    waits = [
        Target(key[0], m, line.versions[m].begun, 0, now)
        for key, line in look.then.lines.items()
        for m in line.tried(look.snapshot.listed(*key))
        if not look.of(key, m).clean
    ]
    version_evidence.unmarked(db, look.evidence, waits)
    if now - (began := look.record.began or now) < WEEK:
        before = "SELECT EXISTS(SELECT 1 FROM runs WHERE completed_at<?)"
        look.older = bool(db.execute(before, (began,)).fetchone()[0])


def view(snapshot: Catalog, *, failed: str | None = None, wait: float = 2) -> Look:
    """What is due now, for whoever only wants to see it."""
    return _look(line_versions.load(wait), snapshot, _plan(snapshot), failed, wait)


def advance(
    snapshot: Catalog,
    *,
    brief: bool = False,
    failed: str | None = None,
    judged: bool = False,
) -> Look:
    """Look, and write what is due. A session start is `brief` and waits for nobody.

    What was found without the lock may be old by then, because another session has acted
    since. So it is all looked at once more under it. T3's lists and our settings are read
    before that. `failed` is why the sync just before did not work.

    `judged` is for whoever has just changed a judgment. It always waits for the lock, because
    a session that holds it may have read the judgment as it was before.
    """
    if not line_versions.switched_on():
        raise HarnessError("line_versions_off")
    wait = 0 if brief else 2
    look = view(snapshot, failed=failed, wait=wait)
    if look.then == look.record and not judged:
        return look
    fresh = snapshot.again()
    plan = _plan(fresh)

    def change(record: Record) -> Record:
        nonlocal look
        look = _look(record, fresh, plan, failed, wait)
        return look.then

    try:
        written = line_versions.write(change, wait=wait)
    except HarnessError as exc:
        if exc.code not in _NOT_NOW:
            raise
        return look
    look.changes, look.record, look.then = look.due, written, written
    return look


class Said(NamedTuple):
    """What a person's word did."""

    key: Key
    model: str
    already: bool
    found: list[Change]  # by the look before it
    line: Line
    trouble: str  # why nobody could ask our runs, or that they may be old


def say(snapshot: Catalog, word: str, target: str, *, by: str, reason: str) -> Said:
    """What a person decided, with the reason in their words.

    It looks at the line first, so nobody lands on a version that failed since the last look.
    If our runs or settings cannot be read, the word counts all the same, and that is said."""
    if not line_versions.switched_on():
        raise HarnessError("line_versions_off")
    if by not in PEOPLE:
        raise HarnessError("line_versions_by")
    most = line_versions.MAX_REASON
    if not reason.strip() or not reason.isprintable() or len(reason) > most:
        raise HarnessError("line_versions_reason")
    synced: str | None = selection.drain(20, 0)["error"]
    fresh, said = snapshot.again(), Said(("", ""), "", True, [], Line(), "")
    try:
        hours = _plan(fresh).hours
    except HarnessError:
        hours = inf

    def looked(record: Record, key: Key, model: str) -> tuple[Record, float, str]:
        try:
            with selection.store() as db:
                last = version_evidence.newest_end(db, key[0], model)
                found, _ = _judge(record, [key], fresh, db, hours)
                stopped = selection.stopped(db)
                if synced and not stopped:
                    stopped = {"code": "sync_failed", "error": synced}
                old = (
                    f"Runs that are not read in yet were not asked. {way_out(stopped)}"
                )
                return found, last, old if stopped else ""
        except (HarnessError, sqlite3.Error) as exc:
            code = getattr(exc, "code", "selection_unreadable")
            found, _ = _judge(record, [key], fresh, None, inf)
            none = f"Our own runs could not be asked ({code}), so nobody knows whether the version that is used now has failed here."
            return found, 0, none

    def change(record: Record) -> Record:
        nonlocal said
        key, model = line_versions.meant(record, fresh, word, target)
        found, last, trouble = looked(record, key, model)
        line, listed = found.line(key), fresh.listed(*key)
        already = line.so_already(word, model, by)
        code = None if already else line.refusal(listed, word, model, by)
        if code == "not_sent_back":
            # Unless it had failed, and this very look has just taken that back.
            already = not record.line(key).refusal(listed, word, model, by)
        if code and not already:
            raise HarnessError(f"line_versions_{code}")
        if not already:
            at, thread = (
                line_versions.now().timestamp(),
                actor.current_actor().thread_id or "",
            )
            line = line.after(Word(at, model, word, by, thread, reason), last)
        said = Said(key, model, already, changes(record, found), line, trouble)
        return replace(found, lines={**found.lines, key: line})

    line_versions.write(change)
    return said


# --- what is said about it ------------------------------------------------------------

_NEXT: Final = "Every session start looks, and so does harness roster upgrade."


def _span(seconds: float) -> str:
    minutes = max(0, int(seconds)) // 60
    return f"{minutes // 60}h {minutes % 60}m"


def way_out(stopped: Mapping[str, Any] | None) -> str:
    """What is wrong with the record of our own runs, and what settles it."""
    if not stopped:
        return ""
    run = "Run harness roster upgrade"
    return {
        "record": "The record of the model versions has to be settled first.",
        "busy": "Another session is writing to the record of our own runs. The next look decides.",
        "unreadable": f"The record of our own runs cannot be read ({stopped.get('error')}).",
        "no_sync": f"Our own runs were never read in. {run}.",
        "sync_failed": f"The last sync of our own runs failed ({stopped.get('error')}). {run} and settle what it reports.",
        "sync_old": f"The last sync of our own runs was {_span(stopped.get('age_seconds', 0))} ago. {run}.",
        "sync_pending": f"Our own runs are not read in completely. {run}.",
        "sync_ahead": "The last sync of our own runs lies in the future. Check the clock of this machine.",
    }[stopped["code"]]


def offer(found: Iterable[tuple[str, str]]) -> str:
    """Only commands that work now, each with what it is for."""
    return " ".join(f"{what}: {command}." for what, command in found if command)


def why_failed(fact: Fact) -> str:
    if fact.why == "does_not_start":
        return "it does not start here"
    return f"it broke the rule {fact.runs[0][1].partition(' ')[2]} in two threads"


def _hand_ins(of: Evidence) -> list[str]:
    """How to mark each hand-in. The condition comes first, so nobody marks blindly."""
    said: list[str] = []
    for run, thread, kind in of.unmarked:
        mark = f"--clean yes -- {run}"
        if kind:
            said.append(
                f"If the code from {thread} needed no correction: harness roster handback {mark}. "
                "If it did, the same with --clean no."
            )
        else:
            said.append(
                f"Nobody said what {thread} did. If it wrote code that needed no correction: "
                f"harness roster handback --kind writer {mark}. "
                "Otherwise name its own kind there, or --clean no."
            )
    if of.more:
        said.append("There are more without a mark.")
    return said


def explain(key: Key, line: Line, model: str, look: Look, *, why: bool = True) -> str:
    """What a version on trial still lacks, and what a person can do about it.

    Without `why` if what holds for every line has been said already."""
    if look.stopped:
        said = f"Nothing is decided about it by itself now. {way_out(look.stopped)} "
        ways = [("To decide it yourself", look.command(key, "use", model))]
        return f"{said if why else ''}{offer(ways)}".strip()
    of, v = look.of(key, model), line.versions[model]
    if of.bad:
        return f"{why_failed(Fact(0, *of.bad)).capitalize()}. The next session that can write leaves it."
    lacks = missing(v, of, look.plan.hours)
    if not lacks:
        return "All conditions are met. The next session that can write says so in the record."
    reasons: list[str] = []
    if "finished_run" in lacks:
        reasons.append("no run on it has finished")
    if "clean_hand_in" in lacks:
        if of.unmarked:
            reasons.append("its hand-ins have no mark yet")
        elif of.returned:
            reasons.append("it has no clean hand-in of written code")
        else:
            reasons.append("no writing was given to it")
    lacking, said = " and ".join(reasons), list[str]()
    if "full_day" in lacks:
        left = v.begun + look.plan.hours * 3600 - line_versions.now().timestamp()
        said.append(f"It is decided in {_span(left)} at the earliest. {_NEXT}")
        if lacking:
            said.append(f"So far {lacking}.")
    else:
        said.append(f"It is not decided yet, because {lacking}. {_NEXT}")
    if "clean_hand_in" in lacks:
        said += _hand_ins(of) if line_versions.may_write() else []
        newest = line.tried(look.snapshot.listed(*key))[0] == model
        if not of.unmarked and newest and "writer" in look.plan.kinds:
            said.append("It gets the next one: harness roster advise --kind writer.")
    if "finished_run" in lacks and of.unclear:
        said.append(
            "Runs that asked for it finished, and it is not clear which answered."
        )
    return " ".join(said)


class Lasting(NamedTuple):
    """What is wrong with a line for as long as nobody settles it."""

    key: Key
    model: str
    text: str
    ways: list[tuple[str, str]]
    mark: str  # empty if nobody can take it away


def mark(key: Key, model: str, what: str, since: float) -> str:
    """What names one message in a command. A later one has another, so an old command
    never takes a newer message away."""
    return hashlib.sha256(repr((key, model, what, since)).encode()).hexdigest()[:8]


def lasting(key: Key, line: Line, look: Look) -> Lasting | None:
    """The version that answers failed, or the one that a person chose is not listed."""
    listed, choice = look.snapshot.listed(*key), line.choice
    names, (model, why) = line.names(listed), line.answer(listed)
    release = ("To let the rule decide again", look.command(key, "release", ""))
    if model is None and names:
        text = f"A person left every version of {key[1]} that T3 lists, so none is given out."
        ways = [(f"To use {m}", look.command(key, "use", m)) for m in sorted(names)]
        return Lasting(key, key[1], text, ways, "")
    if model and (failed := line.versions.get(model, Version()).failed):
        chose = f"the {choice.by} chose it" if choice and why == "chosen" else ""
        other = "every other version that T3 lists failed too or was left"
        text = (
            f"{model} is used, although {why_failed(failed)}, because {chose or other}."
        )
        ways = [
            ("To leave it", look.command(key, "back", model)),
            *(
                ("To use a newer one now", look.command(key, "use", m))
                for m in line.tried(listed)[:1]
            ),
            release,
            ("To try it anew", look.command(key, "allow", model)),
        ]
        named = mark(key, model, "failed", failed.at)
        return Lasting(key, model, text, ways, named)
    if choice and listed is not None and choice.model not in names:
        now = f"{model} is used until it is back" if model else "It lists no other one"
        text = f"T3 does not list {choice.model}, which the {choice.by} chose. {now}."
        named = mark(key, choice.model, "missing", choice.at)
        return Lasting(key, choice.model, text, [release], named)
    return None


def _overdue(stopped: Mapping[str, Any]) -> bool:
    """Not judged for longer than a day, or until somebody sets something right."""
    late = stopped.get("age_seconds", 0) > selection.MAX_SYNC_AGE
    return late or stopped["code"] in ("no_sync", "sync_ahead", "unreadable")


def waiting(look: Look) -> list[str]:
    """What a session start says about what holds now: what is wrong, and what is on trial."""
    said = look.record.notes()
    began, lines = look.record.began, look.record.lines.values()
    if look.older and began and not any(line.words for line in lines):
        day = f"{datetime.fromtimestamp(began, UTC):%d %B}".lstrip("0")
        said.append(
            f"The record of the model versions on this machine began on {day}, and there are runs from before. If there was a record before, what people decided in it is gone. Tell your user."
        )
    alarm = bool(look.record.lines and look.stopped and _overdue(look.stopped))
    if alarm:
        said.append(f"No model version is judged now. {way_out(look.stopped)}")
    trials: list[str] = []
    now = line_versions.now().timestamp()
    for key, line in look.lines():
        if this := lasting(key, line, look):
            known = line.versions.get(this.model, Version())
            if not 0 <= now - known.noted < WEEK:
                quiet = f"harness roster noted {this.mark}" if this.mark else ""
                ways = offer([*this.ways, ("To hear of it again in a week", quiet)])
                title = f"Model version that needs a decision ({key[0]}/{key[1]})"
                said.append(f"{title}: {this.text} {ways}".strip())
        listed = look.snapshot.listed(*key)
        for model in line.tried(listed):
            text = explain(key, line, model, look, why=not alarm)
            stays = f"{line.answer(listed).model} stays in use."
            title = f"New model version on trial: {key[0]}/{model}."
            trials.append(f"{title} {stays} {text}".strip())
    return said + trials
