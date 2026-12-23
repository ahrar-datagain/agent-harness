"""Which version of a model line is in use on this machine, and every step that led there.

The record is one history. Each step has a checksum over its own words and the checksum
before it, so a file proves how far it is whole. The same history stands in two folders.
If one file is the beginning of the other, the longer one is the record. Nothing is ever
joined: two files that go apart stop the lines they differ in, until a person goes on with
what both of them have (`rebuild`).

What is in effect is computed by `State.current` for everybody who asks. It is the last
decision that T3 lists and nobody sent back: the start, what the rule put into use, or
what a person chose. If none is left, another version stands in, and that is no decision.
The rule never touches what a person chose.

One thing nobody can notice: a step that got into one file only, if that file is lost or
put back to an older day before the next look, or cut off exactly at the end of a line.
Whoever made the step was told that it did not stand in both.
"""

from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Final, NamedTuple, cast

from harness_core import files, host, paths, version_files
from harness_core.catalog import Catalog, Listed, model_line, version_key
from harness_core.errors import HarnessError
from harness_core.version_files import File, Step, common, places, sealed, words

type Key = tuple[str, str]

PEOPLE: Final = ("lead", "owner")
MAX_REASON = 500
REBUILD: Final = "harness roster rebuild --by lead --reason WHY"
_FILE: Final = "The file with the model versions"
_RECORD: Final = ("", "")  # the line of a step that is about the record itself
# After these another version can be in effect. A person can decide all but the first and
# the last, and `allow` besides.
_MOVES: Final = ("start", "use", "pin", "back", "release", "stand_in")
_KINDS: Final = (
    *_MOVES,
    "seen",
    "allow",
    "ready",
    "unready",
    "trouble",
    "clear",
    "ask",
)


def switched_on() -> bool:
    """Whether this machine follows model versions at all. Not unless `host.toml` says so.

    Otherwise nothing is read, written or said, and a line gives what T3 lists as newest."""
    try:
        part = host.settings(paths.resolve()).get("model_versions")
    except HarnessError:
        return False
    return isinstance(part, dict) and cast(dict[str, object], part).get("on") is True


def now() -> datetime:
    return datetime.now(UTC)


class Choice(NamedTuple):
    """A version that was decided on, and the step that did it."""

    model: str
    change: int
    since: float
    by: str
    reason: str
    held: bool = False  # a person chose it and has not let go of it
    pinned: bool = False


class Event(NamedTuple):
    """A step, and which version was in effect before and after it."""

    step: Step
    before: str
    after: str


@dataclass
class State:
    """What the steps of one line add up to. Only `_fold` changes one, and it has its own copy."""

    # Every decision that can still be in effect, oldest first. The last one that T3 lists is.
    choices: tuple[Choice, ...] = ()
    started: bool = False
    serving: str = ""  # what the last step left in effect
    sent_back: dict[str, str] = field(default_factory=dict[str, str])  # and by whom
    # When a version was first seen here. What it did well counts from then on.
    known: dict[str, float] = field(default_factory=dict[str, float])
    # When a person allowed it again. What it did badly counts from then on, else always.
    allowed: dict[str, float] = field(default_factory=dict[str, float])
    moved: Event | None = None  # the last thing that the rule changed
    ready: Event | None = None  # this one passed and waits for a person
    answered: int = 0  # the last change that a person made. All before it is answered
    trouble: Choice | None = None  # does not work here, and nor is leaving it
    paused: str = ""  # why nobody but a person can say what is in effect

    @property
    def chosen(self) -> Choice | None:
        return self.choices[-1] if self.choices else None

    @property
    def held(self) -> Choice | None:
        """What a person chose. While there is one, the rule puts nothing into use."""
        return next((c for c in reversed(self.choices) if c.held), None)

    @property
    def pinned(self) -> bool:
        return self.held is not None and self.held.pinned

    @property
    def waits(self) -> str:
        """The version that is recorded as ready. Whether it still is, the runs say."""
        return about(self.ready.step) if self.ready else ""

    def holder(self, model: str | None) -> str:
        """Who chose this version and has not let go of it, or an empty text."""
        found = (c.by for c in reversed(self.choices) if c.held and c.model == model)
        return next(found, "")

    def current(self, listed: Listed | None) -> str | None:
        """The version in effect. Without a list that can be read, the one on record."""
        stood_in = "" if self.serving in self.sent_back else self.serving
        if listed is None:
            return stood_in or (self.chosen.model if self.chosen else None)
        decided = (c.model for c in reversed(self.choices) if c.model in listed)
        if model := next(decided, None):
            return model
        # What stands in stays, so nothing changes with each version that appears.
        return stood_in if stood_in in listed else listed.fallback(self.sent_back)

    def newer(self, listed: Listed) -> str | None:
        """The newest version after the one decided on, whether it was seen here or not."""
        base = self.chosen.model if self.chosen else self.serving
        return listed.newer_than(base, self.sent_back) if base else None

    def trial(self, listed: Listed | None) -> str | None:
        """The version that is tried: a newer one, or one that only stands in."""
        if listed is None or self.pinned or not self.started:
            return None
        current = self.current(listed)
        found = self.newer(listed) or current
        if self.holder(found) or (
            found == current and any(c.model == found for c in self.choices)
        ):
            return None
        return found if found in self.known else None

    def trouble_text(self) -> str:
        if self.trouble is None:
            return ""
        what = {
            "does_not_start": "does not start here",
            "breaks_rules": "broke one of our rules in two threads",
        }.get(self.trouble.reason, "does not work here")
        by = self.holder(self.trouble.model)
        why = (
            f"the {by} chose it"
            if by
            else "there is no earlier version that is known to work here"
        )
        return f"{self.trouble.model} {what}. It stays in use, because {why}."


# --- what a step does ------------------------------------------------------------------


def about(step: Step) -> str:
    """The version that a step is about."""
    return step["before" if step["step"] in ("back", "release") else "model"] or ""


def told(step: Step) -> str:
    return f"“{step['step'].replace('_', ' ')} {about(step)}” by the {step['by']} ({step['reason']})"


def _left(state: State, step: Step) -> tuple[Choice, ...]:
    """The decisions after a version was sent back. Its own ones are over for good.

    What the rule passed over on its way is not known to work, so it goes too. What a
    person chose stays."""
    rest = [c for c in state.choices if c.model != step["before"]]
    by_rule = step["by"] not in PEOPLE and len(rest) < len(state.choices)
    if by_rule and any(c.model == step["model"] for c in rest):
        while rest[-1].model != step["model"] and not rest[-1].held:
            rest.pop()
    return tuple(rest)


def _fold(state: State, step: Step) -> State:
    """The one place that says what a step does, one that is read and one that is planned."""
    kind, model, before = step["step"], step["model"], step["before"]
    at, by, person = step["at"], step["by"], step["by"] in PEOPLE
    if kind not in _KINDS:
        # From a harness that knows more. If a person decided it, nobody here can go on.
        text = f"A newer harness recorded a decision that this one does not know: {told(step)}. Update it, or decide again with harness roster use, back or release."
        return replace(state, paused=text) if person else state
    if not person and (
        (kind == "use" and state.held)
        or (
            kind == "back"
            and state.holder(before)
            and "taken_over" not in step["facts"]
        )
    ):
        return state  # the rule never touches what a person chose
    new = replace(
        state,
        sent_back=dict(state.sent_back),
        known=dict(state.known),
        allowed=dict(state.allowed),
        paused="" if person else state.paused,
        answered=step["n"] if person else state.answered,
    )
    choice = Choice(model, step["n"], at, by, step["reason"], person, kind == "pin")
    if model:
        new.known.setdefault(model, at)
    if kind == "start":
        new.started = True
        new.choices = (choice, *state.choices)
        model = state.serving or model
    elif kind in ("use", "pin"):
        new.choices = (*state.choices, choice)
    elif kind == "back":
        new.sent_back[before] = by
        new.choices = _left(state, step)
    elif kind == "release":
        new.choices = tuple(c._replace(held=False, pinned=False) for c in state.choices)
        if state.pinned:
            # What was listed beside a pin was not tried. Its day begins now.
            tried = {state.serving, model, *(c.model for c in state.choices)}
            new.known = {m: t for m, t in new.known.items() if m in tried}
    elif kind == "allow":
        new.sent_back.pop(model, None)
        new.known[model] = new.allowed[model] = at
    elif kind == "trouble":
        new.trouble = choice
    elif kind == "ask":
        new.paused = f"A damaged file says about it, and nothing proves it: {step['facts'].get('read')}. Decide about this line with harness roster use, back, allow or release."
    if kind in _MOVES and model:
        new.serving = model
    if state.trouble and (
        kind == "clear"
        or (kind == "allow" and state.trouble.model == model)
        or (kind in _MOVES and state.trouble.model != new.serving)
    ):
        new.trouble = None
    event = Event(step, state.serving, new.serving)
    if not person and kind in ("use", "back", "stand_in"):
        new.moved = event
    if kind == "ready":
        new.ready = event
    elif kind in ("release", "unready") or (
        kind in ("use", "pin", "back") and state.waits == about(step)
    ):
        new.ready = None
    return new


# --- the record -----------------------------------------------------------------------


@dataclass
class Record:
    """Every step in its order, and what is wrong with the two files."""

    steps: list[Step] = field(default_factory=list[Step])
    lines: dict[Key, State] = field(default_factory=dict[Key, State])
    files: list[File] = field(default_factory=list[File])
    stored: int = 0  # how many of the steps stand on the disk
    # Why nothing is recorded and no version on trial is handed out: one file is `closed`,
    # the two of them are `split`, or none is whole and the record is `unreadable`.
    health: str = ""
    apart: list[Step] = field(default_factory=list[Step])  # what only one file has then
    busy: bool = False  # somebody is writing the files one after the other

    def plus(self, steps: Iterable[Step]) -> Record:
        """The record with these steps at its end."""
        whole, lines = list(self.steps), dict(self.lines)
        for step in steps:
            step = sealed(whole, step)
            whole.append(step)
            _add(lines, step)
        return replace(self, steps=whole, lines=lines)

    @property
    def began(self) -> float | None:
        """When this harness was first in use here. What worked before was so before it."""
        return next((s["at"] for s in self.steps if s["step"] == "began"), None)

    @property
    def lacking(self) -> list[File]:
        """The files that are not whole or do not have every step that is stored."""
        return [f for f in self.files if f.problem or len(f.steps) < self.stored]

    def notes(self) -> list[str]:
        """What is wrong with a file, for whoever can look after it."""
        if self.busy or not (self.stored or self.health):
            return []
        closed = [
            f"{_FILE} {f.path} cannot be opened."
            for f in self.files
            if f.problem == "closed"
        ]
        if closed:
            rest = "What is in use is read from the other file. "
            return [
                f"{' '.join(closed)} {'' if self.health == 'unreadable' else rest}"
                "Until both can be read nothing is recorded, also no decision of a person, and nothing new is tried. "
                "Look at the disk and at the rights of the folder."
            ]
        both = " and ".join(str(f.path) for f in self.files)
        if self.health == "unreadable":
            return [
                "Neither file with the model versions in use is whole, so no line gives a version by itself: "
                f"{both}. To go on with what they still prove: {REBUILD}."
            ]
        if self.health == "split":
            names = sorted(
                {"/".join(k) for s in self.apart if (k := _key(s)) != _RECORD}
            )
            return [
                f"The two files with the model versions go apart after change {self.stored}: {both}. "
                f"Nothing is recorded, and these lines give no version by themselves: {', '.join(names) or 'none'}. "
                f"All others are served as before. To go on with what both have: {REBUILD}."
            ]
        return [
            f"{_FILE} {f.path} {_what(f, self.stored)} The next session that can write completes it."
            for f in self.lacking
        ]


def _what(file: File, whole: int) -> str:
    """What is wrong with one of the files, if the other one has the record."""
    if not file.problem:
        return f"lacks the last {counted(whole - len(file.steps), 'change')}. The other file has everything."
    return (
        f"is {file.problem}. The other file has {counted(whole, 'change')}. "
        "A later one that stood only here is gone."
    )


def counted(n: int, what: str) -> str:
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def _key(step: Step) -> Key:
    return step["instance"], step["line"]


def _add(lines: dict[Key, State], step: Step) -> None:
    if (key := _key(step)) != _RECORD:
        lines[key] = _fold(lines.get(key) or State(), step)


def _lines(steps: Iterable[Step]) -> dict[Key, State]:
    lines: dict[Key, State] = {}
    for step in steps:
        _add(lines, step)
    return lines


def load(*, mine: bool = False) -> Record:
    """Never raises: whoever starts work needs an answer. `mine` if we hold the lock."""
    if not switched_on():
        return Record()
    found = version_files.read()
    whole = [f.steps for f in found if not f.problem]
    if not whole:
        nothing = all(f.problem == "missing" for f in found)
        return Record(files=found, health="" if nothing else "unreadable")
    steps, split = common(found)
    if not split:
        steps = max(whole, key=len)
    apart: list[Step] = []
    if len(whole) < 2 or split:
        have = {s["id"] for s in steps} | {words(s) for s in steps}
        every = (s for f in found for s in (*f.steps, *f.loose))
        apart = [s for s in every if not have & {s["id"], words(s)}]
    closed = any(f.problem == "closed" for f in found)
    record = Record(
        steps,
        _lines(steps),
        found,
        len(steps),
        "closed" if closed else "split" if apart else "",
        apart,
    )
    record.busy = bool(not mine and record.lacking and _locked_now())
    for key in {_key(s) for s in apart} - {_RECORD}:
        says = " and ".join([told(s) for s in apart if _key(s) == key][-4:])
        text = f"The two files with the model versions say different things about it: {says}."
        record.lines[key] = replace(record.lines.get(key) or State(), paused=text)
    return record


def _locked_now() -> bool:
    try:
        return files.lock_is_held(version_files.lock())
    except HarnessError:
        return False


# --- adding steps ---------------------------------------------------------------------


class Taken(NamedTuple):
    """The steps that count now, and the record as it stands on the disk after them."""

    steps: list[Step]
    record: Record
    mended: list[str]  # what was wrong with a file until now


@dataclass
class Writer:
    """The record under the lock. What is added here is written together."""

    record: Record
    new: list[Step] = field(default_factory=list[Step])
    mended: list[str] = field(default_factory=list[str])

    def add(self, steps: Iterable[Step]) -> None:
        before = len(self.record.steps)
        self.record = self.record.plus(steps)
        self.new += self.record.steps[before:]

    def taken(self) -> Taken:
        return Taken(self.new, self.record, self.mended)


@contextmanager
def _locked(wait: float) -> Generator[None]:
    if not switched_on():
        raise HarnessError("line_versions_off")
    # Asked of the folders. A file that cannot be opened has a name of its own (`load`).
    if not all(files.may_write(path.with_suffix(".lock")) for path in places()):
        raise HarnessError("line_versions_readonly")
    for path in places():
        files.ensure_private_dir(path.parent)
    with files.exclusive_lock(version_files.lock(), timeout_s=wait):
        yield


@contextmanager
def writing(*, wait: float = 2) -> Generator[Writer]:
    """The only way to add steps. They count once they stand in one of the files."""
    with _locked(wait):
        record = load(mine=True)
        if record.health:
            raise HarnessError(f"line_versions_{record.health}")
        writer = Writer(record)
        if record.began is None:
            writer.add([_began()])
        yield writer
        _publish(writer)


def _publish(writer: Writer) -> None:
    """Write both files. It is no failure of the command as long as one has the steps.

    What is wrong with them afterwards is read from the disk, never concluded: a write can
    fail after the new file took its place."""
    whole, before = writer.record.steps, writer.record.stored
    failed: list[HarnessError] = []
    for file in writer.record.files if writer.new else writer.record.lacking:
        try:
            kept = (
                f" It is kept as {version_files.keep(file.path, _stamp())}."
                if file.problem == "damaged"
                else ""
            )
            version_files.write(file.path, whole)
        except HarnessError as exc:
            failed.append(exc)
            continue
        if file.problem and before:
            text = f"{_FILE} {file.path} {_what(file, before)}{kept} It has been written anew."
            writer.mended.append(text)
    writer.record = load(mine=True)
    if [s["id"] for s in writer.record.steps[-1:]] != [s["id"] for s in whole[-1:]]:
        raise failed[0] if failed else HarnessError("line_versions_not_written")


def _stamp() -> str:
    return f"{now():%Y%m%dT%H%M%S}"


def row(
    key: Key,
    step: str,
    model: str,
    before: str | None,
    by: str,
    reason: str,
    *,
    facts: Mapping[str, object] | None = None,
) -> Step:
    return {
        "at": now().timestamp(),
        "instance": key[0],
        "line": key[1],
        "step": step,
        "model": model,
        "before": before,
        "by": by,
        "reason": reason,
        "facts": dict(facts or {}),
    }


def _began() -> Step:
    return row(_RECORD, "began", "", None, "rule", "first_look")


type Decide = Callable[[Record, Catalog], Sequence[Step]]


def follow(snapshot: Catalog, decide: Decide, *, wait: float = 2) -> Taken:
    """Take the steps that `decide` finds due. Read first, and write only if there are any.

    What was read may be old by the time of the lock, because another session has acted on
    a newer list since. So everything is read and decided once more under it.
    """
    record = load()
    due = decide(record, snapshot)
    if record.health or not (due or record.lacking or record.began is None):
        return Taken([], record, [])
    with writing(wait=wait) as writer:
        writer.add(decide(writer.record, snapshot.again()))
    return writer.taken()


# --- what a person decides ------------------------------------------------------------


def _said(by: str, reason: str) -> None:
    if by not in PEOPLE:
        raise HarnessError("line_versions_by")
    if not reason.strip() or not reason.isprintable() or len(reason) > MAX_REASON:
        raise HarnessError("line_versions_reason")


def decided(
    record: Record, snapshot: Catalog, step: str, target: str, *, by: str, reason: str
) -> list[Step]:
    """The steps that this decision makes, none if it is so already, or the refusal.

    Nothing is written. Whoever shows a command asks here first whether it works now.
    """
    _said(by, reason)
    if record.health:
        raise HarnessError(f"line_versions_{record.health}")
    instance, _, asked = target.partition("/")
    line, name = snapshot.line_of(instance, asked), version_key(asked)
    key = (instance, line if (instance, line) in record.lines else model_line(name))
    # None if T3's list cannot be read now. A step that needs no other version than
    # those on record works all the same.
    listed = snapshot.listed(*key)
    if not asked or (key not in record.lines and listed is None):
        raise HarnessError("line_versions_unknown_line")
    state = record.lines.get(key) or State()
    current, held = state.current(listed), state.held
    refused = state.sent_back.get(name)

    def one(kind: str, model: str, before: str | None) -> Step:
        return row(key, kind, model, before, by, reason)

    # What the owner said, only the owner takes back.
    if by != "owner" and (
        (step != "back" and refused == "owner")
        or (step == "back" and state.holder(name) == "owner")
        or (
            step in ("use", "pin", "release")
            and any(c.held and c.by == "owner" for c in state.choices)
        )
    ):
        raise HarnessError("line_versions_owner")
    if step in ("use", "pin"):
        if refused and by != "owner":
            raise HarnessError("line_versions_sent_back")
        if listed is None and name != current:
            raise HarnessError("line_versions_no_list")
        if listed and name not in listed:
            raise HarnessError("line_versions_not_listed")
        wanted = (name, by, True, step == "pin")
        last = state.chosen
        same = last and (last.model, last.by, last.held, last.pinned) == wanted
        if same and not state.paused:
            return []
        again = [one("allow", name, None)] if refused else []
        return [*again, one(step, name, current)]
    if step == "back":
        here = name in state.known or (listed is not None and name in listed)
        if not here or (refused in (by, "owner") and not state.paused):
            raise HarnessError("line_versions_never_here")
        after = _fold(state, sealed(record.steps, one("back", "", name)))
        model = after.current(listed)
        if model is None:
            missing = "no_list" if listed is None else "nothing_left"
            raise HarnessError(f"line_versions_{missing}")
        return [one("back", model, name)]
    if step == "release":
        if held is None and not state.paused:
            raise HarnessError("line_versions_not_held")
        return [one("release", current or state.serving, held.model if held else None)]
    if step == "allow":
        trouble = state.trouble.model if state.trouble else None
        if not refused and name != trouble and not state.paused:
            raise HarnessError("line_versions_not_sent_back")
        return [one("allow", name, None)]
    raise HarnessError("line_versions_step")


def works(record: Record, snapshot: Catalog, step: str, target: str, by: str) -> bool:
    """Whether a command that is about to be shown would do something now."""
    try:
        return bool(decided(record, snapshot, step, target, by=by, reason="shown"))
    except HarnessError:
        return False


def act(snapshot: Catalog, step: str, target: str, *, by: str, reason: str) -> Taken:
    """What a person decided, with the reason in their words. Nothing if it is so already."""
    with writing() as writer:
        steps = decided(
            writer.record, snapshot.again(), step, target, by=by, reason=reason
        )
        writer.add(steps)
    return writer.taken()


def rebuild(snapshot: Catalog, *, by: str, reason: str) -> tuple[Taken, list[Step]]:
    """Go on with what both files prove. Both are kept, and nobody is asked which is right.

    A version that is sent back in either of them stays sent back, whoever did it. What
    else a person had decided comes back to the caller, to be decided once more. What can
    be read and proves nothing stops its line until a person has decided about it.
    """
    _said(by, reason)
    with _locked(2):
        broken = load(mine=True)
        if any(f.problem == "closed" for f in broken.files):
            raise HarnessError("line_versions_closed")
        if not broken.health:
            raise HarnessError("line_versions_sound")
        kept = [
            version_files.keep(f.path, _stamp())
            for f in broken.files
            if f.problem != "missing"
        ]
        steps, split = common(broken.files)
        blank = [File(f.path) for f in broken.files]
        writer = Writer(Record(steps, _lines(steps), blank))
        if writer.record.began is None:
            writer.add([_began()])
        facts: dict[str, object] = {"proven": len(steps), "kept": kept}
        writer.add([row(_RECORD, "rebuilt", "", None, by, reason, facts=facts)])
        lost: list[Step] = []
        for file in broken.files if split else ():
            lost += _over(writer, file, len(steps), snapshot)
        have = {words(s) for s in steps}
        loose = [s for f in broken.files for s in f.loose if words(s) not in have]
        for key in sorted({_key(s) for s in loose} - {_RECORD}):
            read = " and ".join(dict.fromkeys(told(s) for s in loose if _key(s) == key))
            asks = row(key, "ask", "", None, "rule", "unproven", facts={"read": read})
            writer.add([asks])
        _publish(writer)
    return writer.taken(), lost


def _over(writer: Writer, file: File, proven: int, snapshot: Catalog) -> list[Step]:
    """Take over what is sent back at the end of a file, and give what else it decided."""
    tail, lines = file.steps[proven:], _lines(file.steps)
    last = {(_key(s), s["before"]): s for s in tail if s["step"] == "back"}
    over = [s for (key, model), s in last.items() if model in lines[key].sent_back]
    for step in over:
        key, state = _key(step), writer.record.lines.get(_key(step)) or State()
        if state.sent_back.get(step["before"]) in (step["by"], "owner"):
            continue
        again = step | {"model": "", "facts": {"taken_over": step["n"]}}
        after = _fold(state, again).current(snapshot.listed(*key))
        writer.add([again | {"model": after or ""}])
    return [s for s in tail if s["by"] in PEOPLE and s not in over]
