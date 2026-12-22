"""Which version of a model line is in use on this machine, and every step that led there.

A step is a fact with an identity of its own. It never changes and is never removed. All
of them stand in one small file, and the same file lies in two folders. Whoever reads
takes the steps of both together, so a file that is older, missing or damaged takes
nothing away, and there is nothing to compare.

What is in effect is computed from the steps and from what T3 lists, by `State.current`
for everybody who asks: what a person chose, else what the rule put into use, else what
stands in while T3 lists neither. The rule never changes what a person chose, and a
version that was sent back is never served by itself.

Two things nobody can notice: both files put back to an older day, and a step that got
into one file only, whose folder is lost before the next look.
"""

import json
import secrets
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import combinations
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import files, paths
from harness_core.catalog import Catalog, Listed, model_line, version_key
from harness_core.errors import HarnessError

type Key = tuple[str, str]
type Step = dict[str, Any]

PEOPLE: Final = ("lead", "owner")
# What a person can decide. The rule has `use` and `back` too, and besides them `began`,
# `start`, `seen`, `ready`, `stand_in`, `trouble`, `clear` and `repaired`.
DECISIONS: Final = ("use", "back", "pin", "release", "allow")
MAX_REASON = 500
REBUILD: Final = "harness roster rebuild --by lead --reason WHY"
_NAME: Final = "model-versions.json"
_RECORD: Final = ("", "")  # the line of a step that is about the record itself
_FIELDS: Final = {
    "id": str,
    "n": int,
    "at": float,
    "instance": str,
    "line": str,
    "step": str,
    "model": str,
    "before": str,
    "by": str,
    "reason": str,
    "facts": dict,
    # The decisions that a person knew of when they made this one.
    "on": list,
}


def now() -> datetime:
    return datetime.now(UTC)


class Choice(NamedTuple):
    """A version, and the step that put it where it is."""

    model: str
    change: int
    since: float
    by: str
    reason: str
    pinned: bool = False


@dataclass(frozen=True)
class State:
    used: Choice | None = None  # what the rule put into use. None before its first step
    # What people chose. The last one counts until a person ends it. The ones before it
    # count again when it is sent back.
    holds: tuple[Choice, ...] = ()
    serving: str = ""  # what the last step named as the one in effect
    sent_back: Mapping[str, str] = field(default_factory=dict[str, str])  # and by whom
    earlier: tuple[str, ...] = ()  # versions in effect before, oldest first
    # When a version was first seen here. What it did well counts from then on.
    known: Mapping[str, float] = field(default_factory=dict[str, float])
    # When a person allowed it again. What it did badly counts from then on, else always.
    allowed: Mapping[str, float] = field(default_factory=dict[str, float])
    ready: str | None = None  # passed its trial, and it is not for the rule to switch
    trouble: Choice | None = None  # does not work here, and nor is leaving it
    last: tuple[Step, ...] = ()  # the decisions that no later one knew of

    @property
    def held(self) -> Choice | None:
        return self.holds[-1] if self.holds else None

    @property
    def chosen(self) -> Choice | None:
        return self.held or self.used

    @property
    def pinned(self) -> bool:
        return self.held is not None and self.held.pinned

    @property
    def paused(self) -> str:
        """Why nobody but a person can say what is in effect, or an empty text."""
        if any(step["step"] not in DECISIONS for step in self.last):
            return "newer"
        pairs = combinations(self.last, 2)
        return "contradiction" if any(_against(a, b) for a, b in pairs) else ""

    @property
    def owners(self) -> bool:
        """The owner has a part in what has to be settled."""
        return bool(self.paused) and any(s["by"] == "owner" for s in self.last)

    def why_paused(self) -> str:
        said = " and ".join(
            f"“{step['step']} {_about(step)}” by the {step['by']} ({step['reason']})"
            for step in self.last
        )
        again = f"with harness roster use, back or release and --by {'owner' if self.owners else 'lead'}"
        if self.paused == "newer":
            return f"A newer harness recorded a decision that this one does not know: {said}. Update it, or decide again {again}."
        return f"Nobody can tell which of these decisions holds: {said}. Decide once more, {again}."

    def current(self, listed: Listed | None) -> str | None:
        """The version in effect. Without a list that can be read, the one on record."""
        for choice in (*reversed(self.holds), self.used):
            name = choice.model if choice else ""
            if not name or name in self.sent_back:
                continue
            if listed is None or name in listed:
                return name
        if listed is None:
            return None
        return self.former(listed) or listed.fallback(self.sent_back)

    def former(self, listed: Listed, without: Iterable[str] = ()) -> str | None:
        """The last version in effect before this one that can be used again."""
        bad = {*self.sent_back, *without}
        left = (m for m in reversed(self.earlier) if m in listed and m not in bad)
        return next(left, None)

    def newer(self, listed: Listed) -> str | None:
        """The newest version after the one in use, whether it was seen here or not."""
        if self.chosen is None:
            return None
        return listed.newer_than(self.chosen.model, self.sent_back)

    def trial(self, listed: Listed | None) -> str | None:
        """The version that is tried beside the one in use."""
        newer = self.newer(listed) if listed and not self.pinned else None
        return newer if newer in self.known else None

    def trouble_text(self) -> str:
        if self.trouble is None:
            return ""
        what = {
            "does_not_start": "does not start here",
            "breaks_rules": "broke one of our rules in two threads",
        }.get(self.trouble.reason, "does not work here")
        why = (
            f"the {self.held.by} chose it"
            if self.held and self.held.model == self.trouble.model
            else "there is no earlier version to go back to"
        )
        return f"{self.trouble.model} {what}. It stays in use, because {why}."


def _about(step: Step) -> str:
    """The version that a person's decision is about."""
    return step["before" if step["step"] in ("back", "release") else "model"] or ""


def _against(one: Step, two: Step) -> bool:
    """Two decisions that do not end the same whichever of them comes last."""
    kinds = {one["step"], two["step"]}
    if kinds <= {"use", "pin", "release"}:
        same = kinds == {"release"} or _about(one) == _about(two)
        return len(kinds) > 1 or not same
    # Leaving a version and using or allowing it. Two about other versions both hold.
    return (
        "back" in kinds
        and len(kinds) > 1
        and "release" not in kinds
        and _about(one) == _about(two)
    )


def _choice(step: Step, pinned: bool = False) -> Choice:
    return Choice(
        step["model"], step["n"], step["at"], step["by"], step["reason"], pinned
    )


def _fold(state: State, step: Step) -> State:
    kind, model, before, at = step["step"], step["model"], step["before"], step["at"]
    if step["by"] in PEOPLE:
        unknown = tuple(s for s in state.last if s["id"] not in step["on"])
        state = replace(state, last=(*unknown, step))
    known = {model: at} | dict(state.known)
    if kind == "start":
        if state.used:
            return state
        serving = state.serving or model
        return replace(state, used=_choice(step), serving=serving, known=known)
    if kind == "seen":
        return replace(state, known=known)
    if kind == "allow":
        left = {m: by for m, by in state.sent_back.items() if m != model}
        settled = state.trouble is not None and state.trouble.model == model
        return replace(
            state,
            sent_back=left,
            known={**known, model: at},
            allowed={**state.allowed, model: at},
            trouble=None if settled else state.trouble,
        )
    if kind == "trouble":
        return replace(state, trouble=_choice(step))
    if kind == "clear":
        return replace(state, trouble=None)
    if kind == "ready":
        # It stood in for one that T3 no longer lists. Nothing changes but its trial.
        stood_in = not state.holds and state.serving == model
        used = _choice(step) if stood_in else state.used
        return replace(state, ready=model, used=used)
    if kind not in ("use", "pin", "back", "release", "stand_in"):
        return state  # from a harness that knows more. A decision has paused the line
    used, holds, sent_back = state.used, state.holds, state.sent_back
    if kind in ("use", "pin"):
        if step["by"] in PEOPLE:
            holds = (*holds, _choice(step, kind == "pin"))
        else:
            used = _choice(step)
    elif kind == "back":
        sent_back = {**sent_back, before: step["by"]}
        holds = tuple(h for h in holds if h.model != before)
        if used and used.model == before:
            used = _choice(step)
    elif kind == "release":
        if state.pinned:
            # What was listed beside a pin was not tried. Its day begins now.
            tried = {*state.earlier, state.serving, model}
            known = {m: t for m, t in known.items() if m in tried}
        holds = ()
        if used and used.model != model:
            used = _choice(step)
    if model != state.serving:
        gone = (state.serving,) if state.serving else ()
        earlier = (*(m for m in state.earlier if m not in gone), *gone)
        state = replace(state, earlier=earlier, serving=model)
    over = kind != "stand_in" or (state.trouble and state.trouble.model != model)
    return replace(
        state,
        used=used,
        holds=holds,
        known=known,
        sent_back=sent_back,
        ready=state.ready if kind == "stand_in" else None,
        trouble=None if over else state.trouble,
    )


# --- the two files --------------------------------------------------------------------


class _File(NamedTuple):
    path: Path
    steps: list[Step] = []
    problem: str = ""  # missing, damaged or closed


def places() -> tuple[Path, ...]:
    """Two folders that the harness has anyway, and that nobody puts back together."""
    config = paths.resolve()
    return config.data / _NAME, config.state / _NAME


def _valid(value: object) -> list[Step]:
    steps = (
        cast(dict[str, object], value).get("steps") if isinstance(value, dict) else 0
    )
    if not isinstance(steps, list):
        raise ValueError
    for step in cast(list[object], steps):
        if not isinstance(step, dict):
            raise ValueError
        for name, kind in _FIELDS.items():
            item = cast(Step, step).get(name)
            if item is None and name == "before":
                continue
            if type(item) not in ((int, float) if kind is float else (kind,)):
                raise ValueError
    return cast(list[Step], steps)


def _read(path: Path) -> _File:
    try:
        value = files.read_state(path, default=False)
        if value is False and not path.exists():
            return _File(path, problem="missing")
        return _File(path, _valid(value))
    except HarnessError as exc:
        damaged = exc.code == "state_file_invalid"
        return _File(path, problem="damaged" if damaged else "closed")
    except OSError, ValueError:
        return _File(path, problem="damaged")


@dataclass
class Record:
    """Every step in one order that does not depend on the file it stood in."""

    steps: list[Step] = field(default_factory=list[Step])
    files: list[_File] = field(default_factory=list[_File])
    lines: dict[Key, State] = field(default_factory=dict[Key, State])

    def plus(self, steps: Iterable[Step]) -> Record:
        """The record with these steps at its end. They get the next numbers."""
        last = max((step["n"] for step in self.steps), default=0)
        return self.with_known(
            {**step, "n": last + i} for i, step in enumerate(steps, 1)
        )

    def with_known(self, steps: Iterable[Step]) -> Record:
        """The same for steps that have their numbers and come after all the others."""
        whole, lines = list(self.steps), dict(self.lines)
        for step in steps:
            whole.append(step)
            key = (step["instance"], step["line"])
            if key != _RECORD:
                lines[key] = _fold(lines.get(key) or State(), step)
        return Record(whole, self.files, lines)

    @property
    def began(self) -> float | None:
        """When this harness was first in use here. What worked before was so before it."""
        return next((s["at"] for s in self.steps if s["step"] == "began"), None)

    @property
    def unreadable(self) -> bool:
        """There is a record, and nobody can say what is in it."""
        problems = [f.problem for f in self.files]
        return all(problems) and any(p != "missing" for p in problems)

    @property
    def uneven(self) -> list[_File]:
        """The files that lack something the other one has."""
        whole = len(self.steps)
        return [f for f in self.files if whole and len(f.steps) < whole]

    def notes(self) -> list[str]:
        """What is wrong with a file, for whoever can look after it."""
        if self.unreadable:
            where = " and ".join(str(f.path) for f in self.files)
            return [
                "Neither file with the model versions in use can be read, so no line gives a version by itself: "
                f"{where}. Put one of them back, or go on with what can still be read: {REBUILD}."
            ]
        if any(files.lock_is_held(_lock(f.path)) for f in self.uneven):
            return []  # somebody is writing them one after the other
        said: list[str] = []
        for file in self.uneven:
            lacks = len(self.steps) - len(file.steps)
            what = {
                "missing": "is missing",
                "damaged": "is damaged",
                "closed": "cannot be opened",
            }.get(file.problem, f"lacks {lacks} {'step' if lacks == 1 else 'steps'}")
            said.append(
                f"{file.path} {what}. The other file has everything, and the next session that can write completes it."
            )
        return said


def _together(found: list[_File]) -> Record:
    steps = {step["id"]: step for file in found for step in file.steps}
    order = sorted(steps.values(), key=lambda s: (s["n"], s["at"], s["id"]))
    return Record(files=found).with_known(order)


def load() -> Record:
    """Never raises: whoever starts work needs an answer."""
    return _together([_read(path) for path in places()])


# --- adding steps ---------------------------------------------------------------------


class Taken(NamedTuple):
    """The steps that count now, and in which file they do not stand safely yet."""

    steps: list[Step]
    short: list[str]


@dataclass
class Writer:
    """The record under the lock. What is added here is written together."""

    record: Record
    new: list[Step] = field(default_factory=list[Step])
    short: list[str] = field(default_factory=list[str])

    def add(self, steps: Iterable[Step]) -> None:
        before = len(self.record.steps)
        self.record = self.record.plus(steps)
        self.new += self.record.steps[before:]

    def taken(self) -> Taken:
        return Taken(self.new, self.short)


def _lock(path: Path) -> Path:
    return path.with_suffix(".lock")


@contextmanager
def _locked(wait: float) -> Generator[tuple[list[Path], list[str]]]:
    """The files that this session may write, and why it may not write another one.

    A file is written only by whoever holds its own lock, so nobody writes over a step of
    somebody else. A folder that is full or closed does not stop the other one.
    """
    with ExitStack() as held:
        mine: list[Path] = []
        short: list[str] = []
        refused: HarnessError | None = None
        for path in places():
            try:
                files.ensure_private_dir(path.parent)
                held.enter_context(files.exclusive_lock(_lock(path), timeout_s=wait))
                mine.append(path)
            except HarnessError as exc:
                if exc.code == "state_lock_busy":
                    raise
                refused = exc
                short.append(_short(path, exc))
        if refused and not mine:
            if refused.code == "file_permission_denied":
                raise HarnessError("line_versions_readonly") from None
            raise refused
        yield mine, short


def _short(path: Path, exc: HarnessError) -> str:
    return f"{path} could not be written ({exc.code}). The step stands in the other file, and the next look completes this one."


@contextmanager
def writing(*, wait: float = 2) -> Generator[Writer]:
    """The only way to add steps. They count once they stand in one of the files."""
    with _locked(wait) as (mine, short):
        record = load()
        if record.unreadable:
            raise HarnessError("line_versions_unreadable")
        writer = Writer(record)
        if not record.began:
            writer.add([row(_RECORD, "began", "", None, "rule", "first_look")])
        for file in record.uneven:
            if (
                file.path in mine
                and _keep(file)
                and not _write(file.path, record.steps)
            ):
                facts = {"file": str(file.path), "was": file.problem or "behind"}
                writer.add(
                    [
                        row(
                            _RECORD,
                            "repaired",
                            "",
                            None,
                            "rule",
                            "a_file_lacked_steps",
                            facts=facts,
                        )
                    ]
                )
        yield writer
        if writer.new:
            writer.short += short + _publish(mine, writer.record.steps)


def _publish(mine: Sequence[Path], steps: Sequence[Step]) -> list[str]:
    """Write every file. It is no failure of the command as long as one has the steps."""
    failed = {path: exc for path in mine if (exc := _write(path, steps))}
    # It can fail after the new file took its place, and before that is on the disk.
    if len(failed) == len(mine) and not any(
        _read(path).steps == list(steps) for path in mine
    ):
        raise next(iter(failed.values()))
    return [_short(path, exc) for path, exc in failed.items()]


def _write(path: Path, steps: Sequence[Step]) -> HarnessError | None:
    # One step in each line, so that a damaged file still gives the others (`_salvage`).
    text = ",\n".join(json.dumps(step) for step in steps)
    try:
        files.atomic_write(path, f'{{"steps": [\n{text}\n]}}\n'.encode())
    except HarnessError as exc:
        return exc
    return None


def _keep(file: _File) -> bool:
    """Put a damaged file aside, so that nothing is written over it."""
    if file.problem != "damaged":
        return True
    aside = f"{file.path.name}.damaged-{now():%Y%m%dT%H%M%S}"
    try:
        files.atomic_write(file.path.with_name(aside), file.path.read_bytes())
    except HarnessError, OSError:
        return False
    return True


def row(
    key: Key,
    step: str,
    model: str,
    before: str | None,
    by: str,
    reason: str,
    *,
    facts: Mapping[str, object] | None = None,
    on: Iterable[Step] = (),
) -> Step:
    return {
        "id": secrets.token_hex(8),
        "n": 0,
        "at": now().timestamp(),
        "instance": key[0],
        "line": key[1],
        "step": step,
        "model": model,
        "before": before,
        "by": by,
        "reason": reason,
        "facts": dict(facts or {}),
        "on": [decision["id"] for decision in on],
    }


type Decide = Callable[[Record, Catalog], Sequence[Step]]


def follow(snapshot: Catalog, decide: Decide, *, wait: float = 2) -> Taken:
    """Take the steps that `decide` finds due. Read first, and write only if there are any.

    What was read may be old by the time of the lock, because another session has acted on
    a newer list since. So everything is read and decided once more under it.
    """
    record = load()
    if record.unreadable or not (
        decide(record, snapshot) or record.uneven or not record.began
    ):
        return Taken([], [])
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
    if record.unreadable:
        raise HarnessError("line_versions_unreadable")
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

    def one(kind: str, model: str, before: str | None, *on: Step) -> Step:
        return row(key, kind, model, before, by, reason, on=on or state.last)

    # What the owner said, only the owner takes back.
    ends = step in ("use", "pin", "release") or (held and name == held.model)
    if by != "owner" and (
        (step in ("use", "pin", "allow") and state.sent_back.get(name) == "owner")
        or (step != "allow" and ends and held and held.by == "owner")
        or state.owners
    ):
        raise HarnessError("line_versions_owner")
    if step in ("use", "pin"):
        again = [one("allow", name, None)] if name in state.sent_back else []
        if again and by != "owner":
            raise HarnessError("line_versions_sent_back")
        if listed is None and name != current:
            raise HarnessError("line_versions_no_list")
        if listed and name not in listed:
            raise HarnessError("line_versions_not_listed")
        same = held and (held.model, held.by, held.pinned) == (name, by, step == "pin")
        if same and not again and not state.paused:
            return []
        return [*again, one(step, name, current, *again)]
    if step == "back":
        here = name in state.known or (listed is not None and name in listed)
        if not here or (name in state.sent_back and not state.paused):
            raise HarnessError("line_versions_never_here")
        holds = tuple(h for h in state.holds if h.model != name)
        rest = replace(state, holds=holds, sent_back={**state.sent_back, name: by})
        model = rest.current(listed)
        if model is None:
            missing = "no_list" if listed is None else "nothing_left"
            raise HarnessError(f"line_versions_{missing}")
        return [one("back", model, name)]
    if step == "release":
        if held is None and not state.paused:
            raise HarnessError("line_versions_not_held")
        stays = current or (held.model if held else state.serving)
        return [one("release", stays, held.model if held else None)]
    if step == "allow":
        trouble = state.trouble.model if state.trouble else None
        if name not in state.sent_back and name != trouble and not state.paused:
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


def _salvage(path: Path) -> list[Step]:
    """Every step of a damaged file whose own line is whole."""
    found: list[Step] = []
    for line in path.read_bytes().decode(errors="replace").splitlines():
        try:
            found += _valid({"steps": [json.loads(line.strip().rstrip(","))]})
        except ValueError:
            continue
    return found


def rebuild(*, by: str, reason: str) -> tuple[Taken, Record, list[int]]:
    """Go on with what can still be read when neither file is whole. Both are kept.

    Also returns the record as it is then, and the numbers of the steps that are gone.
    """
    _said(by, reason)
    with _locked(2) as (mine, short):
        broken = load()
        if not broken.unreadable:
            raise HarnessError("line_versions_sound")
        damaged = [f for f in broken.files if f.problem == "damaged"]
        if not damaged or not all(map(_keep, damaged)):
            raise HarnessError("line_versions_closed")
        found = [_File(f.path, _salvage(f.path)) for f in damaged]
        writer = Writer(_together(found))
        last = max((s["n"] for s in writer.record.steps), default=0)
        gone = sorted({*range(1, last)} - {s["n"] for s in writer.record.steps})
        facts = {"gone": gone, "kept": last - len(gone)}
        writer.add([row(_RECORD, "rebuilt", "", None, by, reason, facts=facts)])
        writer.short += short + _publish(mine, writer.record.steps)
    return writer.taken(), writer.record, gone
