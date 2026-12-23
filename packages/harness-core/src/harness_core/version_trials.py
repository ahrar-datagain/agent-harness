"""Decide by itself when a new version of a model goes into use, and when it goes back.

Nothing is written before a complete sync of our own runs and with T3's list in order, so
it does not matter which command runs first after an install. Until then every reader gets
what the build before gave. What a decision rests on is read once more in the transaction
that writes it. A session that may only read goes the same way and names what is due.
"""

import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from typing import Any, Final, NamedTuple

from harness_core import line_versions, selection, version_evidence
from harness_core.catalog import Catalog, Listed, newest_of
from harness_core.errors import HarnessError
from harness_core.line_versions import (
    PEOPLE,
    Failed,
    Key,
    Record,
    State,
    Step,
    Taken,
    about,
)
from harness_core.version_evidence import Evidence, Target

# Another session is writing, or this one may not. What is due stays due.
_NOT_NOW: Final = tuple(
    f"{record}_{why}"
    for record in ("line_versions", "selection")
    for why in ("readonly", "busy", "locked")
)


class Plan(NamedTuple):
    lines: set[Key]  # those that somebody asks for
    hours: int  # how long a version is on trial at least
    kinds: frozenset[str] = frozenset()  # the work that the newest one on trial gets


def _plan(snapshot: Catalog) -> Plan:
    """The lines somebody put in the order. T3 lists many more, and nobody asks for those.

    A line that did work here lately is one too. The ledger says which (`_look`)."""
    from harness_core import roster_advice

    policy = roster_advice.Advice(snapshot).policy
    named = (
        s.partition("/") for order in policy.orders.values() for s in order["lines"]
    )
    lines = {(i, snapshot.line_of(i, name)) for i, _, name in named}
    return Plan(lines, policy.trial_hours, policy.trial)


@dataclass
class Look:
    """What one look found, and what it changed."""

    snapshot: Catalog
    recorded: Record  # as it stands on the disk
    record: Record  # with the steps below
    plan: Plan
    steps: list[Step] = field(default_factory=list[Step])  # recorded by this look
    due: list[Step] = field(default_factory=list[Step])  # not recorded by this session
    trouble: str = ""  # what went wrong with the copy of the record
    # Why nothing is judged now, for every line and for single ones.
    stopped: dict[str, Any] | None = None
    lists: dict[Key, dict[str, Any]] = field(default_factory=dict[Key, dict[str, Any]])
    targets: list[Target] = field(default_factory=list[Target])
    evidence: dict[tuple[str, str], Evidence] = field(
        default_factory=dict[tuple[str, str], Evidence]
    )
    # How much each version on trial did.
    counts: Mapping[tuple[str, str], dict[str, int]] = field(
        default_factory=dict[tuple[str, str], dict[str, int]]
    )

    def of(self, key: Key, model: str | None) -> Evidence:
        return self.evidence.get((key[0], model or "")) or Evidence()

    def command(self, step: str, target: str) -> str:
        """A command that works now, with the least word it takes, or an empty text."""
        for by in PEOPLE if line_versions.may_write() else ():
            if line_versions.works(self.recorded, self.snapshot, step, target, by):
                return f"harness roster {step} {target} --by {by} --reason WHY"
        return ""


def _age(state: State, model: str) -> float:
    return line_versions.now().timestamp() - state.seen[model]


def missing(state: State, model: str, of: Evidence, hours: int) -> list[str]:
    """What a version on trial still lacks."""
    checks = {
        "full_day": _age(state, model) >= hours * 3600,
        "finished_run": of.finished,
        "clean_hand_in": of.clean,
    }
    return [name for name, met in checks.items() if not met]


def ready(key: Key, state: State, model: str, look: Look) -> bool | None:
    """Whether a version on trial meets every condition now. None if nobody can tell."""
    if look.stopped or key in look.lists:
        return None
    of = look.of(key, model)
    return not of.bad and not missing(state, model, of, look.plan.hours)


def _start(key: Key, state: State, listed: Listed, look: Look) -> list[Step]:
    """What a line begins with: the newest version that is known to work here, else the
    newest one that T3 lists and that has not failed here, else the newest one."""
    bad = {m.key for m in listed.models if look.of(key, m.key).bad}
    out = {*state.sent_back, *bad}
    left = [m.key for m in listed.models if m.key not in out]
    worked = newest_of(m for m in left if look.of(key, m).worked)
    model = worked or listed.newest(out)
    if bad and not model:
        # Rather one that T3 calls old than one that failed.
        model = listed.fallback(out) or listed.newest(state.sent_back)
    reason = "worked_here" if worked else "newest_listed"
    facts = {"list": listed.checked_at, "worked": look.of(key, model).worked}
    found = [line_versions.row(key, "start", model or "", "", "rule", reason, facts)]
    return found if model else []


def _noticed(key: Key, state: State, listed: Listed) -> list[Step]:
    """Every newer version that T3 lists now. Its trial begins with this step."""
    if not state.in_use or state.pinned:
        return []
    facts, served = {"list": listed.checked_at}, state.served(listed)
    return [
        line_versions.row(key, "seen", model, served, "rule", "newer_listed", facts)
        for model in listed.newer_than(state.in_use, state.sent_back)
        if model not in state.seen
    ]


def _worked(
    key: Key, state: State, listed: Listed, look: Look, kept: set[str]
) -> list[Step]:
    """Which versions are known to work, where that differs from what is written.

    It is taken back if the run is still there and counts no longer, and no other one does.
    """
    found = {m: look.of(key, m).worked or "" for m in state.known(listed)}
    facts = {
        model: run
        for model, run in found.items()
        if bool(run) != (model in state.worked) and (run or state.worked[model] in kept)
    }
    row = line_versions.row(key, "worked", "", "", "rule", "ran", {"worked": facts})
    return [row] if facts else []


def _verdicts(key: Key, state: State, listed: Listed, look: Look) -> list[Step]:
    """What follows from the evidence for one line. What failed is sent back first, then at
    most one goes into use. Each target is what everybody gets after that very step."""
    steps: list[Step] = []
    tried, was = state.tried(listed), look.recorded.lines.get(key) or state

    def add(step: str, model: str, before: str, reason: str) -> None:
        nonlocal state
        of = before if step == "back" else model
        facts = {"list": listed.checked_at, "served": of == state.served(listed)}
        facts |= {"rule": ""} if step == "back" else {}
        facts |= look.of(key, of).facts() | look.counts.get((key[0], of), {})
        if of in tried:
            facts["hours"] = round(_age(state, of) / 3600, 1)
        row = line_versions.row(key, step, model, before, "rule", reason, facts)
        steps.append(row)
        state = line_versions.after(state, {**row, "n": 0})

    def without(model: str) -> State:
        return replace(state, sent_back={**state.sent_back, model: "rule"})

    def sweep(served: str | None) -> None:
        """Send back all that failed but the one in use and the one that everybody gets,
        whether it was ever on trial or not, and whether T3 lists it now or not."""
        spared = {served, state.in_use, *state.sent_back}
        for model in sorted(state.known(listed) - spared):
            if bad := look.of(key, model).bad:
                add("back", without(model).served(listed) or "", model, bad)

    passed = next((m for m in tried if ready(key, state, m, look)), None)
    # What everybody got until now is judged below. One that stands in only since the facts
    # of this very look is not spared.
    sweep(was.served(listed))
    current, taken = state.served(listed) or "", "" if state.held else passed
    bad, chosen = look.of(key, current).bad, state.held and current == state.in_use
    if taken:
        # Also if it stands in already: now it is decided.
        add("use", taken, current, "conditions_met")
    elif passed and state.ready != passed:
        add("ready", passed, current, "conditions_met")  # a person decides
    elif not passed and state.ready in tried:
        add("unready", state.ready, current, "conditions_lost")
    if bad and not taken and not chosen:
        left = without(current)
        # Only to one that is known to work, also if its run is too old to be kept, and only
        # if it is what everybody then gets.
        model = left.older(listed, left.worked)
        if model and (current == state.in_use or left.served(listed) == model):
            add("back", model, current, bad)
    sweep(state.served(listed))
    return steps


def _judge(look: Look, db: sqlite3.Connection) -> None:
    """The steps that are due, from one reading of everything they rest on."""
    synced = selection.synced_at(db)
    lists = {
        key: listed
        for key in sorted(look.record.lines.keys() | look.plan.lines)
        if key not in look.lists and (listed := look.snapshot.listed(*key))
    }

    def state(key: Key) -> State:
        return look.record.lines.get(key) or State()

    def read(keys: Iterable[Key]) -> None:
        look.targets = _targets(look, {key: lists[key] for key in keys}, synced)
        look.evidence = version_evidence.read(db, look.targets)

    def take(steps: Iterable[Step]) -> None:
        look.record = look.record.plus(steps)
        look.due = look.record.steps[len(look.recorded.steps) :]

    if new := [key for key in lists if not state(key).in_use]:
        read(new)
        take([s for key in new for s in _start(key, state(key), lists[key], look)])
    take([s for key in lists for s in _noticed(key, state(key), lists[key])])
    read(lists)
    lost = [
        run
        for key in lists
        for model, run in state(key).worked.items()
        if not look.of(key, model).worked
    ]
    kept = version_evidence.kept(db, lost) if lost else set[str]()
    take([s for key in lists for s in _worked(key, state(key), lists[key], look, kept)])
    look.counts = version_evidence.counts(db, _on_trial(look, lists))
    take([s for key in lists for s in _verdicts(key, state(key), lists[key], look)])
    waits = [t for t in _on_trial(look, lists) if not look.evidence[t[:2]].clean]
    version_evidence.unmarked(db, look.evidence, waits)


def _targets(
    look: Look, lists: Mapping[Key, Listed | None], until: float
) -> list[Target]:
    return [
        Target(key[0], m, was.seen.get(m, 0), was.allowed.get(m, 0), until)
        for key, listed in lists.items()
        for was in (look.record.lines.get(key) or State(),)
        for m in was.known(listed)
    ]


def _failed(look: Look, db: sqlite3.Connection) -> Failed:
    """What plainly does not work here, of every line. A person who leaves a version has to
    know that also while nothing is judged, because T3's list or the last sync is no good."""
    keys = look.record.lines.keys() | look.plan.lines
    lists = {key: look.snapshot.listed(*key) for key in keys}
    targets = _targets(look, lists, line_versions.now().timestamp())
    unread = [t for t in targets if t[:2] not in look.evidence]
    try:
        found = look.evidence | version_evidence.read(db, unread)
    except sqlite3.Error:
        return {}  # No sync of this build has read our runs yet, and that is said.
    lines = {key: look.record.lines.get(key) or State() for key in keys}
    return {
        key: {m for m in lines[key].known(listed) if found[key[0], m].bad}
        for key, listed in lists.items()
    }


def _on_trial(look: Look, lists: Mapping[Key, Listed]) -> list[Target]:
    tried = {
        (key[0], model)
        for key, listed in lists.items()
        if key in look.record.lines
        for model in look.record.lines[key].tried(listed)
    }
    return [t for t in look.targets if (t.instance, t.model) in tried]


def _look(
    record: Record,
    snapshot: Catalog,
    plan: Plan,
    failed: str | None,
    wait: float,
    runs: sqlite3.Connection | None = None,
) -> Look:
    """`runs` is the record of our runs if somebody holds it already."""
    look = Look(snapshot, record, record, plan)
    if record.broken:
        look.stopped = {"code": "record"}
        return look
    try:
        with nullcontext(runs) if runs else selection.store(wait=wait) as db:
            look.plan.lines.update(selection.recent_lines(db))
            look.lists = _list_troubles(look)
            if failed:
                look.stopped = {"code": "sync_failed", "error": failed}
            else:
                look.stopped = selection.stopped(db)
            if look.stopped is None:
                _judge(look, db)
            look.recorded.failed = _failed(look, db)
    except (HarnessError, sqlite3.Error) as exc:
        code = getattr(exc, "code", "selection_unreadable")
        if code.startswith("line_versions"):
            raise
        # What was found until then is half of it, so nothing of that is due.
        look = Look(snapshot, record, record, plan)
        codes = {"selection_missing": "no_sync", "selection_locked": "busy"}
        look.stopped = {"code": codes.get(code, "unreadable"), "error": code}
        look.lists = _list_troubles(look)
    return look


def _list_troubles(look: Look) -> dict[Key, dict[str, Any]]:
    keys = look.record.lines.keys() | look.plan.lines
    return {k: t for k in sorted(keys) if (t := look.snapshot.list_trouble(*k))}


def view(snapshot: Catalog) -> Look:
    """What is due now, for whoever only wants to see it."""
    return _look(line_versions.load(), snapshot, _plan(snapshot), None, 2)


def advance(
    snapshot: Catalog, *, brief: bool = False, failed: str | None = None
) -> Look:
    """Notice, then judge. A session start is `brief` and waits for no other session.

    Read first, and write only if a step is due. What was read may be old by then, because
    another session has acted since. So all of it is judged once more, while nobody can
    change our runs or the record. `failed` is why the sync just before did not work.
    """
    wait = 0 if brief else 2
    look = _look(line_versions.load(wait), snapshot, _plan(snapshot), failed, wait)
    if not look.due:
        return look
    # T3's lists and our settings are read before the locks (`line_versions.write`).
    fresh = snapshot.again()
    plan = _plan(fresh)

    def decide(record: Record, runs: sqlite3.Connection) -> list[Step]:
        nonlocal look
        look = _look(record, fresh, plan, failed, wait, runs)
        return look.due

    try:
        held = selection.store(write=True, wait=wait)
        taken = line_versions.write(decide, wait=wait, runs=held)
    except HarnessError as exc:
        if exc.code not in _NOT_NOW:
            raise
        return look
    # From here on it is what stands on the disk, and not what was going to.
    look.steps, look.due, look.trouble = taken.steps, [], taken.trouble
    look.recorded = look.record = taken.record
    return look


def act(snapshot: Catalog, step: str, target: str, *, by: str, reason: str) -> Taken:
    """What a person decided. It works also while nobody can ask our runs or settings."""
    failed: Failed = {}
    with suppress(HarnessError):
        failed = view(snapshot).recorded.failed
    return line_versions.act(
        snapshot, step, target, by=by, reason=reason, failed=failed
    )


# --- what is said about it ------------------------------------------------------------

_BAD: Final[Mapping[str, str]] = {
    "does_not_start": "does not start here",
    "breaks_rules": "broke one of our rules in two threads",
}
WHERE: Final = "\0"  # stands for the providers until it is known how many say the same
_NEXT: Final = "Every session start looks, and so does harness roster upgrade."
_LATER: Final = "by the next session that can record it"


def _span(seconds: float) -> str:
    minutes = max(0, int(seconds)) // 60
    return f"{minutes // 60}h {minutes % 60}m"


def way_out(stopped: Mapping[str, Any]) -> str:
    """What is wrong with the record of our own runs, and what settles it."""
    run = "Run harness roster upgrade"
    return {
        "record": "The record of the model versions in use has to be settled first.",
        "busy": "Another session is writing to the record of our own runs. The next look decides.",
        "unreadable": f"The record of our own runs cannot be read ({stopped.get('error')}).",
        "no_sync": f"Our own runs were never read in. {run}.",
        "sync_failed": f"The last sync of our own runs failed ({stopped.get('error')}). {run} and settle what it reports.",
        "sync_old": f"The last sync of our own runs was {_span(stopped.get('age_seconds', 0))} ago. {run}.",
        "sync_pending": f"Our own runs are not read in completely. {run}.",
        "sync_ahead": "The last sync of our own runs lies in the future. Check the clock of this machine.",
    }[stopped["code"]]


def hindrance(key: Key, look: Look) -> str:
    """Why nothing is judged about a line now, or an empty text."""
    if trouble := look.lists.get(key):
        return trouble["text"]
    return way_out(look.stopped) if look.stopped else ""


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


def offer(found: Iterable[tuple[str, str]]) -> str:
    """Only commands that work now, each with what it is for."""
    return " ".join(f"{what}: {command}." for what, command in found if command)


def explain(key: Key, state: State, model: str, look: Look, *, why: bool = True) -> str:
    """Why a version on trial is not in use yet, and what a person can do about it.

    Without `why` if what holds for every line has been said already."""
    use = look.command("use", f"{key[0]}/{model}")
    if reason := hindrance(key, look):
        text = f"Nothing is decided about it by itself now. {reason}"
        # The list of one line is said with it. The rest holds for every line.
        said = [text] if why or key in look.lists else []
        return " ".join([*said, offer([("To decide it yourself", use)])]).strip()
    of = look.of(key, model)
    if of.bad:
        return f"It {_BAD[of.bad]}, so it is not taken."
    lacks = missing(state, model, of, look.plan.hours)
    if not lacks and state.held:
        release = look.command("release", "/".join(key))
        ways = [("To use it", use), ("To let the rule decide again", release)]
        return f"It is ready, and the {state.by} chose {state.in_use}, so nothing changes by itself. {offer(ways)}".strip()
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
    lacking = " and ".join(reasons)
    said: list[str] = []
    if "full_day" in lacks:
        left = _span(look.plan.hours * 3600 - _age(state, model))
        said.append(f"It is decided in {left} at the earliest. {_NEXT}")
        if lacking:
            said.append(f"So far {lacking}.")
    elif lacking:
        said.append(f"It is not decided yet, because {lacking}. {_NEXT}")
    if "clean_hand_in" in lacks:
        said += _hand_ins(of) if line_versions.may_write() else []
        newest = state.tried(look.snapshot.listed(*key))[0] == model
        if not of.unmarked and newest and "writer" in look.plan.kinds:
            said.append("It gets the next one: harness roster advise --kind writer.")
    if "finished_run" in lacks and of.unclear:
        said.append(
            "Runs that asked for it finished, and it is not clear which answered."
        )
    return " ".join(said)


def failing(key: Key, state: State, look: Look) -> str:
    """That the version everybody gets does not work here, and what a person can do."""
    listed = look.snapshot.listed(*key)
    model = state.served(listed)
    if model is None or not (bad := look.of(key, model).bad):
        return ""
    by = state.by if state.held and model == state.in_use else ""
    why = f"the {by} chose it" if by else "no earlier version is known to work here"
    tried = [m for m in state.tried(listed) if m != model]
    ways = [
        ("To leave it", look.command("back", f"{key[0]}/{model}")),
        *(
            ("To use a newer one now", look.command("use", f"{key[0]}/{m}"))
            for m in tried[:1]
        ),
        ("To let the rule decide again", look.command("release", "/".join(key))),
        ("To count anew from now", look.command("allow", f"{key[0]}/{model}")),
    ]
    return f"{model} {_BAD[bad]}. It stays in use, because {why}. {offer(ways)}".strip()


def standing_in(key: Key, state: State, look: Look) -> str:
    """That T3 does not list the version in use, and what everybody gets meanwhile."""
    listed = look.snapshot.listed(*key)
    if not state.in_use or listed is None or state.in_use in listed:
        return ""
    gone = f"T3 does not list {state.in_use} now."
    if not listed.models:
        return f"{gone} It lists no other version of {key[1]} either."
    if (model := state.served(listed)) is None:
        ways = [
            (f"To use {m.key} all the same", look.command("use", f"{key[0]}/{m.key}"))
            for m in listed.models
        ]
        return f"{gone} Every version that it lists was sent back, so none is given out. {offer(ways)}".strip()
    use = look.command("use", f"{key[0]}/{model}")
    return f"{gone} {model} stands in until it is back. {offer([('To decide on it', use)])}".strip()


def said_once(texts: Iterable[tuple[str, str, str]]) -> list[str]:
    """One line for each thing to say, whatever the number of providers it is about.

    Each text comes with its provider and with what is said for that one only."""
    found: dict[str, dict[str, str]] = {}
    for text, instance, own in texts:
        found.setdefault(text, {})[instance] = own
    lines: list[str] = []
    for text, by_name in found.items():
        same = len(set(by_name.values())) == 1
        own = [t if same else f"{name}: {t}" for name, t in by_name.items() if t]
        where = text.replace(WHERE, ", ".join(by_name))
        lines.append(" ".join([where, *(own[:1] if same else own)]))
    return lines


def _overdue(stopped: Mapping[str, Any]) -> bool:
    """Not judged for longer than a day, or until somebody sets something right."""
    age = stopped.get("age_seconds", 0)
    late = age > selection.MAX_SYNC_AGE
    return late or stopped["code"] in ("no_sync", "sync_ahead", "unreadable")


def waiting(look: Look) -> list[str]:
    """What a session start says: what is wrong with the record, what does not work, what
    stands in, and what is on trial. Everything is what holds now, and none of it is kept."""
    said = [*filter(None, [look.trouble]), *look.record.notes()]
    stopped = look.stopped
    alarm = bool(look.record.lines and stopped and _overdue(stopped))
    if stopped and alarm:
        said.append(f"No model version is judged now. {way_out(stopped)}")
    wrong, gone, trials = (list[tuple[str, str, str]]() for _ in range(3))
    away = f"Model version in use that is missing: %s ({WHERE})."
    fails = f"Model version that does not work: %s ({WHERE})."
    trial = f"New model version on trial: %s ({WHERE})."
    # A step that this session could not record has not happened.
    due = {(s["instance"], s["line"], about(s)): s for s in look.due}
    for key, state in sorted(look.recorded.lines.items()):
        if key not in look.plan.lines:
            # Nobody asks for this line now. What is recorded of it stays right.
            continue
        listed = look.snapshot.listed(*key)
        current = state.served(listed) or ""
        if text := standing_in(key, state, look):
            gone.append((away % state.in_use, key[0], text))
        tried = state.tried(listed)
        for model in dict.fromkeys([*tried, current]):
            step = due.get((*key, model))
            stays = f"{current} stays in use. " if model != current else ""
            if step and step["step"] == "back":
                to = f" Then {step['model']} is used." if model == current else ""
                wrong.append(
                    (fails % model, key[0], f"{stays}It is left {_LATER}.{to}")
                )
            elif step and step["step"] == "use":
                text = f"All conditions are met. It is put into use {_LATER}."
                trials.append((trial % model, key[0], stays + text))
            elif model == current and (text := failing(key, state, look)):
                wrong.append((fails % model, key[0], text))
            elif model in tried and not (
                # What is ready is said by `version_news` for its seven days.
                state.ready == model and ready(key, state, model, look) is not False
            ):
                text = explain(key, state, model, look, why=not alarm)
                trials.append((trial % model, key[0], (stays + text).strip()))
    return [*said, *said_once([*wrong, *gone, *trials])]
