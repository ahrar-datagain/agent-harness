"""Decide by itself when a new version of a model goes into use, and when it goes back.

Nothing is written before a complete sync of our own runs and with T3's list in order, so
it does not matter which command runs first after an install. Until then every reader gets
what the build before gave. What a decision rests on is read once more under the lock of
the record. A session that may only read goes the same way and names what is due.
"""

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple

from harness_core import line_versions, selection, version_evidence
from harness_core.catalog import Catalog, Listed
from harness_core.errors import HarnessError
from harness_core.line_versions import PEOPLE, Key, Record, State
from harness_core.version_evidence import Evidence, Target
from harness_core.version_files import Step

# Another session is writing, or this one may not. What is due stays due.
_NOT_NOW: Final = ("line_versions_readonly", "state_lock_busy")


class Plan(NamedTuple):
    lines: set[Key]  # those that somebody asks for
    hours: int  # how long a version is on trial at least


def _plan(snapshot: Catalog) -> Plan:
    """The lines somebody put in the order. T3 lists many more, and nobody asks for those.

    A line that did work here lately is one too. The ledger says which (`_look`)."""
    from harness_core import roster_advice

    policy = roster_advice.Advice(snapshot).policy
    named = (
        s.partition("/") for order in policy.orders.values() for s in order["lines"]
    )
    lines = {(i, snapshot.line_of(i, name)) for i, _, name in named}
    return Plan(lines, policy.trial_hours)


@dataclass
class Look:
    """What one look found, and what it changed."""

    snapshot: Catalog
    recorded: Record  # as it stands on the disk
    record: Record  # with the steps below
    plan: Plan
    steps: list[Step] = field(default_factory=list[Step])  # recorded by this look
    due: list[Step] = field(default_factory=list[Step])  # not recorded by this session
    mended: list[str] = field(default_factory=list[str])  # a file this look wrote anew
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
        for by in PEOPLE:
            if line_versions.works(self.recorded, self.snapshot, step, target, by):
                return f"harness roster {step} {target} --by {by} --reason WHY"
        return ""


def _age(state: State, model: str) -> float:
    return line_versions.now().timestamp() - state.known[model]


def missing(state: State, model: str, of: Evidence, hours: int) -> list[str]:
    """What a version on trial still lacks."""
    checks = {
        "full_day": _age(state, model) >= hours * 3600,
        "finished_run": of.finished,
        "clean_hand_in": of.clean,
    }
    return [name for name, met in checks.items() if not met]


def ready(key: Key, state: State, look: Look) -> bool | None:
    """Whether the version on trial meets every condition now. None if nobody can tell."""
    model = state.trial(look.snapshot.listed(*key))
    if model is None:
        return False
    if look.stopped or key in look.lists:
        return None
    of = look.of(key, model)
    return not of.bad and not missing(state, model, of, look.plan.hours)


def _start(key: Key, state: State, listed: Listed, look: Look) -> list[Step]:
    """What a line begins with: the newest version that really worked here before this
    harness was in use, else the newest one that T3 lists."""
    left = [m for m in listed.models if m.key not in state.sent_back]
    did = [
        m for m in left if look.of(key, m.key).finished and not look.of(key, m.key).bad
    ]
    worked = Listed(tuple(did)).fallback(())
    model = worked or listed.newest(state.sent_back)
    if model is None:
        return []
    facts = {"list": listed.checked_at, "worked": look.of(key, model).finished}
    reason = "worked_here" if worked else "newest_listed"
    return [line_versions.row(key, "start", model, None, "rule", reason, facts=facts)]


def _noticed(key: Key, state: State, listed: Listed) -> list[Step]:
    """What T3 lists now, where it differs from what the last step said."""
    current = state.current(listed)
    if current is None or not state.started:
        # Said by whoever asks for the line. There is no step to take.
        return []
    facts = {"list": listed.checked_at}
    steps: list[Step] = []

    def add(step: str, model: str, before: str, reason: str) -> None:
        steps.append(
            line_versions.row(key, step, model, before, "rule", reason, facts=facts)
        )

    if current != state.serving:
        again = state.chosen is not None and current == state.chosen.model
        if state.serving in state.sent_back:
            why = "sent_back"
        elif again or state.serving in listed:
            why = "listed_again"
        else:
            why = "no_longer_listed"
        add("stand_in", current, state.serving, why)
    newer = state.newer(listed)
    if newer and newer not in {*state.known, current} and not state.pinned:
        add("seen", newer, current, "newer_listed")
    return steps


def _verdicts(key: Key, state: State, listed: Listed, look: Look) -> list[Step]:
    """What follows from the evidence for one line. The trial first, then what is in use."""
    steps: list[Step] = []
    current, tried = state.current(listed), state.trial(listed)
    if current is None:
        return steps

    def add(step: str, model: str, before: str | None, reason: str, about: str) -> None:
        facts = {"list": listed.checked_at} | look.of(key, about).facts()
        if about == tried:
            facts["hours"] = round(_age(state, about) / 3600, 1)
            facts |= look.counts.get((key[0], about), {})
        steps.append(
            line_versions.row(key, step, model, before, "rule", reason, facts=facts)
        )

    if tried:
        of, passed = look.of(key, tried), ready(key, state, look)
        if passed and not state.held:
            # Also if it is in use already in place of another one: now it is decided.
            add("use", tried, current, "conditions_met", tried)
            return steps
        if passed and state.waits != tried:
            # A person decides here.
            add("ready", tried, current, "conditions_met", tried)
        elif of.bad and tried != current:
            add("back", current, tried, of.bad, tried)
        elif not passed and state.waits == tried:
            add("unready", tried, current, "conditions_lost", tried)
    of = look.of(key, current)
    if of.bad is None:
        if state.trouble and state.trouble.model == current:
            add("clear", current, None, "works_again", current)
        return steps
    # A decision that T3 lists and that is known to work. What a person chose stays.
    earlier = (
        choice.model
        for choice in reversed(state.choices)
        if choice.model != current
        and choice.model in listed
        and look.of(key, choice.model).sound
    )
    if not state.holder(current) and (former := next(earlier, None)):
        add("back", former, current, of.bad, current)
    elif state.trouble is None:
        # Whoever asks for the line is told until somebody has settled it.
        add("trouble", current, None, of.bad, current)
    return steps


def _judge(look: Look, db: sqlite3.Connection) -> None:
    """The steps that are due, from one reading of everything they rest on."""
    synced, snapshot = selection.synced_at(db), look.snapshot
    lists = {
        key: listed
        for key in sorted(look.record.lines.keys() | look.plan.lines)
        if key not in look.lists and (listed := snapshot.listed(*key))
    }

    def state(key: Key) -> State:
        return look.record.lines.get(key) or State()

    lines = [key for key in lists if not state(key).paused]
    new = [key for key in lines if not state(key).started]
    began = min(look.record.began or synced, synced)
    look.targets = [
        Target(i, m, since, was.allowed.get(m, 0), until)
        for i, line in lines
        if (was := state((i, line)))
        for m, since, until in (
            [(m.key, 0, began) for m in lists[i, line].models]
            if (i, line) in new
            else [(m, since, synced) for m, since in was.known.items()]
        )
    ]
    look.evidence = version_evidence.read(db, look.targets)

    def take(steps: Iterable[Step]) -> None:
        before = len(look.record.steps)
        look.record = look.record.plus(steps)
        look.due += look.record.steps[before:]

    take([s for key in new for s in _start(key, state(key), lists[key], look)])
    # What worked before the start is no trial.
    settled = {(key[0], m.key) for key in new for m in lists[key].models}
    look.targets = [t for t in look.targets if (t.instance, t.model) not in settled]
    look.evidence = {of: e for of, e in look.evidence.items() if of not in settled}
    take([s for key in lines for s in _noticed(key, state(key), lists[key])])
    trials = {
        (key[0], model) for key in lines if (model := state(key).trial(lists[key]))
    }
    look.counts = version_evidence.counts(db, _named(look, trials))
    old = [key for key in lines if key not in new]
    take([s for key in old for s in _verdicts(key, state(key), lists[key], look)])
    waits = {
        (key[0], model)
        for key in lines
        if (model := state(key).trial(lists[key])) and not look.of(key, model).clean
    }
    version_evidence.unmarked(db, look.evidence, _named(look, waits))


def _named(look: Look, of: Iterable[tuple[str, str]]) -> list[Target]:
    wanted = set(of)
    return [t for t in look.targets if (t.instance, t.model) in wanted]


def _look(record: Record, snapshot: Catalog, failed: str | None, wait: float) -> Look:
    look = Look(snapshot, record, record, _plan(snapshot))
    if record.health:
        look.stopped = {"code": "record"}
        look.lists = _list_troubles(look)
        return look
    try:
        with selection.store(wait=wait) as db:
            look.plan.lines.update(selection.recent_lines(db))
            look.lists = _list_troubles(look)
            if failed:
                look.stopped = {"code": "sync_failed", "error": failed}
            else:
                look.stopped = selection.stopped(db)
            if look.stopped is None:
                _judge(look, db)
    except HarnessError as exc:
        codes = {"selection_missing": "no_sync", "selection_locked": "busy"}
        look.stopped = {"code": codes.get(exc.code, "unreadable"), "error": exc.code}
        look.lists = _list_troubles(look)
    return look


def _list_troubles(look: Look) -> dict[Key, dict[str, Any]]:
    keys = look.record.lines.keys() | look.plan.lines
    return {k: t for k in sorted(keys) if (t := look.snapshot.list_trouble(*k))}


def view(snapshot: Catalog) -> Look:
    """What is due now, for whoever only wants to see it."""
    return _look(line_versions.load(), snapshot, None, 2)


def advance(
    snapshot: Catalog, *, brief: bool = False, failed: str | None = None
) -> Look:
    """Notice, then judge. A session start is `brief` and waits for no other session.

    `failed` is why the sync just before this look did not work. Then nothing is judged.
    """
    wait = 0 if brief else 2
    looks: list[Look] = []

    def decide(record: Record, snapshot: Catalog) -> list[Step]:
        looks.append(_look(record, snapshot, failed, wait))
        return looks[-1].due

    try:
        taken = line_versions.follow(snapshot, decide, wait=wait)
    except HarnessError as exc:
        if exc.code not in _NOT_NOW:
            raise
        return looks[-1]
    look = looks[-1]
    # From here on it is what stands on the disk, and not what was going to.
    look.steps, look.due = taken.steps, []
    look.recorded = look.record = taken.record
    look.mended = taken.mended
    return look


# --- what is said about it ------------------------------------------------------------


def _span(seconds: float) -> str:
    minutes = max(0, int(seconds)) // 60
    return f"{minutes // 60}h {minutes % 60}m"


def way_out(stopped: Mapping[str, Any]) -> str:
    """What is wrong with the record of our own runs, and what settles it."""
    run = "Run harness roster upgrade"
    return {
        "record": "The two files with the model versions have to be settled first.",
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
    """How to mark each hand-in. The condition comes first, so that nobody marks blindly."""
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


def explain(key: Key, state: State, look: Look, *, why: bool = True) -> str:
    """Why a version is not in use yet, and what a person can do about it.

    Without `why` if what holds for every line has been said already."""
    model = state.trial(look.snapshot.listed(*key)) or ""
    by_hand = offer(
        [("To decide it yourself", look.command("use", f"{key[0]}/{model}"))]
    )
    if reason := hindrance(key, look):
        text = f"Nothing is decided about it by itself now. {reason}"
        # The list of one line is said with it. The rest holds for every line.
        return f"{text if why or key in look.lists else ''} {by_hand}".strip()
    of = look.of(key, model)
    lacks = missing(state, model, of, look.plan.hours)
    if state.held and not lacks:
        ways = [
            ("To use it", look.command("use", f"{key[0]}/{model}")),
            ("To let the rule decide again", look.command("release", "/".join(key))),
        ]
        return f"It is ready, and the {state.held.by} chose {state.held.model}, so nothing changes by itself. {offer(ways)}".strip()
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
        said.append(f"It is decided in {left} at the earliest.")
        if lacking:
            said.append(f"So far {lacking}.")
    elif lacking:
        said.append(f"It is not decided yet, because {lacking}.")
    if "clean_hand_in" in lacks:
        said += _hand_ins(of)
    if "finished_run" in lacks and of.unclear:
        said.append(
            "Runs that asked for it finished, and T3 does not show that it alone answered. They count for nothing."
        )
    return " ".join(said)


def remedy(key: Key, state: State, look: Look) -> str:
    """What a person can do about a version that does not work."""
    listed = look.snapshot.listed(*key)
    model, tried = state.current(listed), state.trial(listed)
    newer = tried if tried != model else None
    ways = [
        ("To leave it", look.command("back", f"{key[0]}/{model}")),
        (
            "To use the newer one now",
            newer and look.command("use", f"{key[0]}/{newer}"),
        ),
        ("To let the rule decide again", look.command("release", "/".join(key))),
        (
            "To keep it and count anew from now",
            look.command("allow", f"{key[0]}/{model}"),
        ),
    ]
    return offer((what, command or "") for what, command in ways)


def _said_once(texts: Iterable[tuple[str, str, str]], start: str) -> list[str]:
    """One line for each version, whatever the number of providers that list it."""
    found: dict[str, dict[str, list[str]]] = {}
    for model, instance, text in texts:
        found.setdefault(model, {}).setdefault(text, []).append(instance)
    lines: list[str] = []
    for model, by_text in found.items():
        where = ", ".join(sorted({i for names in by_text.values() for i in names}))
        said = (
            next(iter(by_text))
            if len(by_text) == 1
            else " ".join(f"{', '.join(names)}: {t}" for t, names in by_text.items())
        )
        lines.append(f"{start} {model} ({where}). {said}")
    return lines


def _overdue(stopped: Mapping[str, Any]) -> bool:
    """Not judged for longer than a day, or until somebody sets something right."""
    age = stopped.get("age_seconds", 0)
    late = age > selection.MAX_SYNC_AGE
    return late or stopped["code"] in ("no_sync", "sync_ahead", "unreadable")


def waiting(look: Look) -> list[str]:
    """What a session start says: what is damaged, what does not work, what is on trial."""
    said = [*look.mended, *look.record.notes()]
    stopped = look.stopped
    alarm = bool(look.record.lines and stopped and _overdue(stopped))
    if stopped and alarm:
        said.append(f"No model version is judged now. {way_out(stopped)}")
    trouble: list[tuple[str, str, str]] = []
    trials: list[tuple[str, str, str]] = []
    later = "The next session that can record it"
    due = {(s["instance"], s["line"], s["step"]): s for s in look.due}
    for key, state in sorted(look.record.lines.items()):
        if key not in look.plan.lines:
            # Nobody asks for this line now. What is recorded of it stays right.
            continue
        if {(*key, "use"), (*key, "back")} & due.keys():
            # A switch that this session could not record has not happened.
            state = look.recorded.lines[key]
        if state.paused:
            said.append(f"{'/'.join(key)} gives no version. {state.paused}")
            continue
        listed = look.snapshot.listed(*key)
        current, tried = state.current(listed), state.trial(listed)
        if step := due.get((*key, "back")):
            # Not said to be taken, because this session could not record it.
            text = f"{later} goes back to {step['model']}."
            trouble.append((step["before"], key[0], text))
            tried = None if tried == step["before"] else tried
        if step := due.get((*key, "use")):
            now = "It" if step["before"] == step["model"] else step["before"]
            text = (
                f"{now} stays in use. All conditions are met. {later} puts it into use."
            )
            trials.append((step["model"], key[0], text))
            tried = None
        if state.trouble:
            text = f"{state.trouble_text()} {remedy(key, state, look)}"
            trouble.append((state.trouble.model, key[0], text.strip()))
        if tried is None:
            continue
        if tried == current:
            stays = (
                "It is used already, because no version that was decided on is listed."
            )
        else:
            stays = f"{current} stays in use."
        if (*key, "seen") in due:
            text = "Its trial starts with the next session that can record it."
        elif state.waits == tried and ready(key, state, look) is not False:
            continue  # said by `version_news` for its seven days
        else:
            text = explain(key, state, look, why=not alarm)
        trials.append((tried, key[0], f"{stays} {text}".strip()))
    return [
        *said,
        *_said_once(trouble, "Model version that does not work:"),
        *_said_once(trials, "New model version on trial:"),
    ]
