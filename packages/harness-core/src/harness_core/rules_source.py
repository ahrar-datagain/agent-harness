"""The one source of a person's general rules: its form, what each reader gets of it, and how a rule comes in, goes out and comes back.

The source is one Markdown file, private to one machine (`rules.md` in the config folder). Under each rule stands a comment: why
it is there, whose word it was, by what one sees that it is kept, until when it holds, and for whom. No agent ever reads a comment.
What an agent reads is written from here and nowhere else (`written`), so no provider's file is changed by hand.

A rule never gets lost: whatever leaves the source, by whichever way, lies in the archive beside it. A source that can't be read
as a whole is used for nothing. docs/shared-rules.md has the form."""

import hashlib
import os
import re
import time
from collections.abc import Callable, Generator, Iterable, Mapping, Set
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, host, migration_view, neighbours, paths, start_provider
from harness_core.errors import HarnessError
from harness_core.memory.folders import Signature, signature

NAME: Final = "rules.md"
ARCHIVE: Final = "rules-archive.md"
END: Final = "<!-- end -->"
"""The last line. A source that was cut off can still be read, and the rules that are missing would be missed by nobody."""
CLAUDE, CODEX, ANTIGRAVITY, LEADS = "claude", "codex", "antigravity", "leads"
PROVIDERS: Final = (CLAUDE, CODEX, ANTIGRAVITY)
WHY, WHOSE, FOR, ON, BUT, UNTIL, STAYS = "why", "whose", "for", "on", "but", "until", "stays"  # fmt: skip
WHEN: Final = "when"
EVENTS: Final = ("routed", "delegate", "edit")
WORDS: Final = (WHY, WHOSE, "seen by", UNTIL, FOR, ON, BUT, WHEN, STAYS, "corrected")
OF_ALL: Final = (FOR, ON, BUT)
"""What may stand under a heading too. Then it holds for each rule there that says nothing else itself."""
ALL: Final = "all"
"""Said as `for` or `on` of a rule that comes in: it is for everybody, whatever the one was that it replaces."""
NEW: Final = "New"
"""The part for a rule that nobody could sort in."""
_NOTE: Final = re.compile(r"<!--(.*?)-->", re.S)
_THEIRS: Final = re.compile(r"the (?:owner|person)\b", re.I)
_UNKNOWN: Final = re.compile(r"not noted\b", re.I)
_LEAD: Final = re.compile(r"\*\*(.+?)\*\*", re.S)


class Wrong(ValueError):
    """What is wrong with the source, for a person."""


@dataclass(frozen=True)
class Rule:
    name: str
    part: str
    text: str
    """As an agent reads it, without the comment."""
    note: Mapping[str, str]
    lines: tuple[int, int] = field(compare=False)
    """The first line and the one after the last, in the source."""

    @property
    def theirs(self) -> bool:
        """The person's own word, or one of which nobody knows whose it was. Only a person ends such a rule."""
        return bool(_THEIRS.match(self.note[WHOSE]) or _UNKNOWN.match(self.note[WHOSE]))

    @property
    def readers(self) -> frozenset[str]:
        return frozenset(_names(self.note.get(FOR, "")) or PROVIDERS)

    @cached_property
    def events(self) -> frozenset[str]:
        return frozenset(_names(self.note.get(WHEN, "")))

    def here(self, machine: str) -> bool:
        on, but = _names(self.note.get(ON, "")), _names(self.note.get(BUT, ""))
        return machine not in but and (not on or machine in on)

    def meets(self, other: Rule) -> bool:
        """Whether anybody reads both. Whoever leads reads the file of their provider as well."""
        if self.events and other.events and self.events.isdisjoint(other.events):
            return False
        together = self.readers & other.readers
        led = LEADS in self.readers | other.readers
        mine, its = _names(self.note.get(ON, "")), _names(other.note.get(ON, ""))
        same = not mine or not its or bool({*mine} & {*its})
        away = {*mine} and {*mine} <= {*_names(other.note.get(BUT, ""))}
        away = away or {*its} and {*its} <= {*_names(self.note.get(BUT, ""))}
        return (bool(together) or led) and same and not away


type Groups = dict[tuple[str, str | None], tuple[Rule, ...]]


@dataclass(frozen=True)
class Source:
    raw: str
    title: str
    rules: tuple[Rule, ...]
    parts: tuple[str, ...]

    def get(self, name: str) -> Rule | None:
        return next((one for one in self.rules if one.name == name), None)

    @cached_property
    def _groups(self) -> Callable[[str], Groups]:
        rules = self.rules

        @lru_cache(maxsize=1)
        def on(machine: str) -> Groups:
            groups = dict[tuple[str, str | None], list[Rule]]()
            for rule in rules:
                if not rule.here(machine):
                    continue
                for reader in rule.readers:
                    for event in rule.events or (None,):
                        groups.setdefault((reader, event), []).append(rule)
            return {key: tuple(group) for key, group in groups.items()}

        return on

    def matching(
        self, reader: str, machine: str, event: str | None = None
    ) -> tuple[Rule, ...]:
        if reader not in (*PROVIDERS, LEADS):
            raise Wrong(f"unknown reader {reader!r}")
        if event is not None and event not in EVENTS:
            raise Wrong(f"unknown event {event!r}")
        return self._groups(machine).get((reader, event), ())


def _names(text: str) -> list[str]:
    return [one.strip() for one in text.split(",") if one.strip()]


def named(text: str) -> str:
    """What a rule is called: its first words, those in bold if it begins with any."""
    lead = _LEAD.match(text.removeprefix("- "))
    words = re.findall(r"\w+", lead[1] if lead else text)
    return "-".join(words[:6]).lower()


def _note(comment: str, number: int) -> dict[str, str]:
    said = dict[str, str]()
    for piece in re.split(r"\s\|\s", re.sub(r"\s+", " ", comment).strip()):
        word, mark, text = piece.partition(":")
        if not mark or word.strip() not in WORDS or word.strip() in said:
            raise Wrong(f"line {number}: the comment has {piece[:40]!r}, and a comment knows only {', '.join(WORDS)}, each once")  # fmt: skip
        said[word.strip()] = text.strip()
    if odd := {*_names(said.get(FOR, ""))} - {*PROVIDERS, LEADS}:
        raise Wrong(f"line {number}: nobody is called {min(odd)!r}. A rule is for {', '.join(PROVIDERS)} or {LEADS}")  # fmt: skip
    if LEADS in _names(said.get(FOR, "")) and len(_names(said[FOR])) > 1:
        raise Wrong(f"line {number}: whoever leads reads the file of their provider too, so a rule is for {LEADS} or for providers")  # fmt: skip
    if WHEN in said:
        events = [one.strip() for one in said[WHEN].split(",")]
        if len(set(events)) != len(events) or not set(events) <= set(EVENTS):
            raise Wrong(
                f"line {number}: {WHEN} needs one or more of {', '.join(EVENTS)}, each once. Got {said[WHEN]!r}"
            )
    return said


def read(raw: str) -> Source:
    """The whole source, or `Wrong` with the line. Nothing is passed over: a rule that is written wrongly would reach nobody."""
    lines = raw.rstrip().split("\n")
    if lines[-1].strip() != END:
        raise Wrong(f"it isn't whole, because its last line is not {END}")
    title, part, common = "", "", dict[str, str]()
    rules, parts = dict[str, Rule](), list[str]()
    number, last = 0, len(lines) - 1
    while number < last:
        line = lines[number]
        if line.startswith("<!--"):
            size = _through(lines, number, last)
            if part and not any(one.part == part for one in rules.values()):
                common = _note(_NOTE.sub(r"\1", "\n".join(lines[number:size])), number + 1)  # fmt: skip
                if odd := common.keys() - {*OF_ALL}:
                    raise Wrong(f"line {number + 1}: under a heading stands only {', '.join(OF_ALL)}, not {min(odd)}")  # fmt: skip
            elif title:
                raise Wrong(f"line {number + 1}: a comment that belongs to no rule")
            number = size
        elif line.startswith("- "):
            end = number + 1
            while end < last and (not lines[end].strip() or lines[end].startswith(" ")):
                if "<!--" in lines[end]:
                    end = _through(lines, end, last)
                    break
                end += 1
            rule = _rule(lines, number, end, part, common)
            if not part and not title:
                raise Wrong(f"line {number + 1}: a rule before the title")
            if rule.name in rules:
                raise Wrong(f"line {number + 1}: a second rule begins with {rule.name!r}. Let one of them begin with other words")  # fmt: skip
            rules[rule.name], number = rule, end
        else:
            if line.startswith("## "):
                part, common = line[3:].strip(), {}
                if not part or part in parts:
                    raise Wrong(f"line {number + 1}: a heading without a name, or one that is there already")  # fmt: skip
                parts.append(part)
            elif line.startswith("# ") and not title:
                title = line[2:].strip()
            elif line.strip():
                raise Wrong(f"line {number + 1}: neither a heading nor a rule. A rule begins with '- '")  # fmt: skip
            number += 1
    if not title or not rules:
        raise Wrong("it has no title or no rule")
    return Source(raw, title, tuple(rules.values()), tuple(parts))


def _through(lines: list[str], at: int, last: int) -> int:
    for number in range(at, last):
        if "-->" in lines[number]:
            return number + 1
    raise Wrong(f"line {at + 1}: a comment that doesn't end")


def _rule(lines: list[str], at: int, end: int, part: str, common: Mapping[str, str]) -> Rule:  # fmt: skip
    whole = "\n".join(lines[at:end])
    notes = _NOTE.findall(whole)
    if len(notes) != 1 or whole.rstrip()[-3:] != "-->":
        raise Wrong(f"line {at + 1}: a rule needs one comment behind it, with {WHY} and {WHOSE}")  # fmt: skip
    note = _note(notes[0], at + 1)
    if lacks := [word for word in (WHY, WHOSE) if not note.get(word)]:
        raise Wrong(f"line {at + 1}: the rule doesn't say {' and '.join(lacks)}")
    rest = {k: v for k, v in common.items() if k not in note and not (k in (ON, BUT) and note.keys() & {ON, BUT})}  # fmt: skip
    text = _NOTE.sub("", whole).rstrip()
    if not (name := named(text)):
        raise Wrong(f"line {at + 1}: a rule without words")
    return Rule(name, part, text, {**note, **rest}, (at, end))


_STARTS: Final = "first for every eligible new thread and helper. Give a reason for exceptions. Leave all existing threads alone."  # fmt: skip
_OLD_STARTS: Final = (
    _STARTS + " A reviewer’s provider must have written none of the piece."
)


def starting(config: paths.HarnessPaths) -> str:
    choice = start_provider.read(config, time.time())
    if not choice.until:
        return ""
    from harness_core import goes_on

    return f"- **{choice.project} only.** Before {choice.until.isoformat()}, choose {goes_on.NAMES[choice.provider]} {_STARTS}"  # fmt: skip


def current(config: paths.HarnessPaths | None, text: str) -> str:
    """Refresh a cached choice before delivery. Without a configuration, drop it on handover."""
    if _STARTS not in text:
        return text
    start = starting(config) if config else ""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if (
            line.startswith("- **")
            and " only.** Before " in line
            and line.endswith((_STARTS, _OLD_STARTS))
        ):
            if start:
                lines[i] = start
            else:
                del lines[i]
                if i < len(lines) and not lines[i]:
                    del lines[i]
            break
    return "\n".join(lines)


def written(
    source: Source, reader: str, machine: str, leads: Path, start: str = ""
) -> str:
    """What this provider reads on this machine, or whoever leads. Empty if there is nothing for them."""
    mine = source.matching(reader, machine)
    directs = reader != LEADS and source.matching(LEADS, machine)
    if not mine and not (
        directs and any(source.matching(reader, machine, event) for event in EVENTS)
    ):
        return start + "\n" if start else ""
    if reader == LEADS:
        head = ["# The rules for whoever leads others", "", "They come on top of the general rules, which you have read already."]  # fmt: skip
    else:
        head = [f"# {source.title}", "", f"Written for `{machine}` from one source by `harness rules`. Never change this file."]  # fmt: skip
        if directs:
            head[-1] += f" If a person talks to you or you start agents, T3 supplies the rules for leads. If missing, read `{leads}` first. Receiving them grants no project role."  # fmt: skip
    out = [*head, ""]
    if start:
        out.extend((start, ""))
    at = ""
    for one in mine:
        if one.part != at:
            at = one.part
            out += [""] * (out[-1] != "") + [f"## {at}", ""]
        out.append(one.text)
    return "\n".join(out) + "\n"


def place(config: paths.HarnessPaths) -> Path:
    return config.config / NAME


def leads_file(config: paths.HarnessPaths) -> Path:
    """What only whoever leads needs, as this machine has it. `rules_lead` says it into their conversations."""
    return config.data / "rules" / "leads.md"


def me(config: paths.HarnessPaths) -> str:
    """What this machine is called in the rules: as the others call it, and otherwise as it calls itself."""
    return neighbours.name_here(config.state) or os.uname().nodename.split(".")[0]


_loaded: tuple[Path, Signature, Source] | None = None


def _read(file: Path) -> Source | None:
    global _loaded
    try:
        stamp = signature(file.lstat())
    except FileNotFoundError:
        return None
    cached = _loaded
    if cached and cached[:2] == (file, stamp):
        return cached[2]
    try:
        raw = host.read(file)
    except HarnessError:
        now = signature(file.lstat())
        if stamp == now:
            raise
        stamp, raw = now, host.read(file)
    if raw is None:
        return None
    try:
        one = read(raw.decode())
    except UnicodeDecodeError as exc:
        raise Wrong(f"{file.name} is not UTF-8") from exc
    _loaded = file, stamp, one
    return one


def load(config: paths.HarnessPaths) -> Source | None:
    """The source on this machine. None where it is kept somewhere else, or nowhere."""
    return _read(place(config))


def source(config: paths.HarnessPaths) -> tuple[Source, str] | None:
    if one := load(config):
        return one, me(config)
    here = files.read_state(config.state / "rules/here.json")
    if not isinstance(here, dict):
        raise Wrong("the receipt for the general rules is invalid")
    if not (copy := received(config, here)):
        return None
    name = here.get("name")
    if not isinstance(name, str) or not name or not (one := _read(copy)):
        raise Wrong("the received rules or the name of this machine are missing")
    return one, name


def stamp(config: paths.HarnessPaths) -> Signature | None:
    """Whether the source was changed: one question to the disk, for whoever asks all the time."""
    try:
        return signature(place(config).lstat())
    except OSError:
        return None


def day(at: float | None = None) -> str:
    return f"{datetime.fromtimestamp(at) if at else datetime.now():%-d %b %Y}"


def lines_of(text: str, note: Mapping[str, str]) -> list[str]:
    """A rule as it stands in the source. What somebody has said can't end the comment, or become a word of it."""

    def safe(one: str) -> str:
        one = re.sub(r"\s+", " ", one).strip()
        return re.sub(r"\s\|\s", " / ", one).replace("-->", "->").replace("<!--", "<-")

    if WHEN in note and not note[WHEN]:
        raise Wrong(f"{WHEN} needs an event")
    said = " | ".join(f"{word}: {safe(note[word])}" for word in WORDS if note.get(word))
    text = _NOTE.sub("", text).strip()
    return [*(text if text.startswith("- ") else f"- {text}").split("\n"), f"  <!-- {said} -->"]  # fmt: skip


def with_rule(source: Source, part: str, text: str, note: Mapping[str, str], out: Set[str] = frozenset()) -> Source:  # fmt: skip
    """The same with one rule more, at the end of its part, and without those in `out`. A part that isn't there yet comes last.
    Nothing comes behind the last line of the source, which begins like a comment too."""
    lines, new = source.raw.rstrip().split("\n"), lines_of(text, note)
    at = last = len(lines) - 1
    if inside := [one for one in source.rules if one.part == part]:
        at = inside[-1].lines[1]
    elif part in source.parts:
        at = 1 + next(number for number, line in enumerate(lines) if line.startswith("## ") and line[3:].strip() == part)  # fmt: skip
        while at < last and (lines[at].startswith("<!--") or not lines[at].strip()):
            at = _through(lines, at, last) if lines[at].startswith("<!--") else at + 1
        new = [*([""] if lines[at - 1].strip() else []), *new, ""]
    else:
        new = [f"## {part}", "", *new, ""]
    return _edited(lines, [(at, at, new), *_out(source, out)])


def _out(source: Source, names: Set[str]) -> list[tuple[int, int, list[str]]]:
    return [(*one.lines, []) for one in source.rules if one.name in names]


def _edited(lines: list[str], edits: Iterable[tuple[int, int, list[str]]]) -> Source:
    """All at once and read only at the end: a new rule may be called like one that goes, and that one may be the only one."""
    for start, end, new in sorted(edits, key=lambda one: one[:2], reverse=True):
        lines[start:end] = new
    return read("\n".join(lines) + "\n")


def put(source: Source, part: str, text: str, note: Mapping[str, str], replaces: Iterable[str] = ()) -> tuple[Source, Rule]:  # fmt: skip
    """A rule that comes in, for others or for none. In the part of the first one it takes its place, and for whom that one was it is as
    well, unless `note` says otherwise. In another part only that part and `note` say for whom it is."""
    old = [one for name in replaces if (one := source.get(name))]
    names = {one.name for one in old}
    given = {word: said for word, said in note.items() if said != ALL or word not in (FOR, ON)}  # fmt: skip
    if old and WHEN not in given:
        if any(one.events != old[0].events for one in old):
            raise Wrong("these rules apply at different times. Replace them separately")
        if old[0].events:
            given[WHEN] = old[0].note[WHEN]
    if old and old[0].part == part:
        anew = {
            one for some in ({FOR}, {ON, BUT}) if some & note.keys() for one in some
        }
        kept = {word: said for word, said in own(old[0], source).items() if word in OF_ALL and word not in anew}  # fmt: skip
        edits = [(*old[0].lines, lines_of(text, kept | given)), *_out(source, names - {old[0].name})]  # fmt: skip
        new = _edited(source.raw.rstrip().split("\n"), edits)
    else:
        new = with_rule(source, part, text, given, names)
    rule = new.get(named(text.strip()))
    assert rule
    still = {word: rule.note[word] for word in OF_ALL if note.get(FOR if word == FOR else ON) == ALL and word in rule.note}  # fmt: skip
    if still:
        raise Wrong(f"all that stands under {part} is {whom(still)}, so nothing there is for everybody. Name another part: --in PART")  # fmt: skip
    return new, rule


def whom(note: Mapping[str, str]) -> str:
    """For whom a rule is, in words. Empty if it is for everybody."""
    limits = {FOR: "only for", ON: "only on", BUT: "not on"}
    return ", ".join(f"{limit} {note[word]}" for word, limit in limits.items() if note.get(word))  # fmt: skip


def without(source: Source, names: Set[str]) -> Source:
    out = _out(source, names)
    return _edited(source.raw.rstrip().split("\n"), out) if out else source


def changed(source: Source, name: str, text: str, note: Mapping[str, str]) -> Source:
    """The same with other words for one rule, at its place. What its comment says otherwise stays."""
    if (rule := source.get(name)) is None:
        return source
    lines = source.raw.rstrip().split("\n")
    lines[slice(*rule.lines)] = lines_of(text, {**own(rule, source), **note})
    return read("\n".join(lines) + "\n")


def own(rule: Rule, source: Source) -> dict[str, str]:
    """The comment of a rule as it stands there itself, without what its heading gives."""
    lines = source.raw.split("\n")[slice(*rule.lines)]
    return _note(_NOTE.findall("\n".join(lines))[0], rule.lines[0] + 1)


@contextmanager
def turn(config: paths.HarnessPaths) -> Generator[None]:
    """Whoever changes the source reads and writes it in one turn, so that nobody writes over the change of another."""
    config.ensure_state_dir(config.state / "rules")
    with files.exclusive_lock(config.state / "rules/source.lock", timeout_s=30):
        yield


def keep(config: paths.HarnessPaths, new: Source, gone: Mapping[str, str] | None = None) -> None:  # fmt: skip
    """Write the source anew. Whatever was in it and isn't any more goes into the archive first, with the reason in `gone`. So
    the archive is right also if this is cut off between the two.
    The same words for other readers are another rule, and only the older one says whose they were."""
    if old := load(config):
        left, gone = _left(old, new), gone or {}
        left += [one for name in gone if (one := old.get(name)) and one not in left and one != new.get(name)]  # fmt: skip
        _archive(config, left, new, gone)
    config.ensure_config_dir(config.config)
    files.atomic_write(place(config), new.raw.encode())


def _left(old: Source, new: Source) -> list[Rule]:
    """Also a rule that has other words now: those may have been somebody's own."""
    there = {(one.text, one.events) for one in new.rules}
    return [one for one in old.rules if (one.text, one.events) not in there]


def vanished(config: paths.HarnessPaths, before: Source, now: Source) -> list[str]:
    """Somebody has changed the source by hand. What they took out goes into the archive all the same."""
    kept = archived(config)
    new = [
        one
        for one in _left(before, now)
        if one.name not in kept
        or "\n".join(lines_of(one.text, one.note)) not in kept[one.name][1]
    ]
    _archive(config, new, now, {})
    return [one.name for one in new]


def _archive(config: paths.HarnessPaths, out: Iterable[Rule], new: Source, why: Mapping[str, str]) -> None:  # fmt: skip
    file = config.config / ARCHIVE
    text = (host.read(file) or b"").decode()
    names = {one.name for one in new.rules}
    more = ""
    for one in out:
        block = "\n".join(lines_of(one.text, one.note))
        usual = "the rule changed" if one.name in names else "taken out by hand"
        reason = re.sub(r"\s+", " ", why.get(one.name, usual))
        more += f"\n## {one.name}\n\nOut since {day()}: {reason}\nFrom: {one.part}\n\n{block}\n"  # fmt: skip
    if more:
        text = text or "# General rules that no longer hold\n\n`harness rules back NAME` brings one back.\n"  # fmt: skip
        config.ensure_config_dir(config.config)
        files.atomic_write(file, (text + more).encode())


def archived(config: paths.HarnessPaths) -> dict[str, tuple[str, str]]:
    """What lies in the archive, by name: why it went, and the block with all about it. Of two with one name the later one."""
    text = (host.read(config.config / ARCHIVE) or b"").decode()
    blocks = re.split(r"(?m)^(?=## )", text)[1:]
    return {
        one.split("\n", 1)[0][3:]: (one.split("Out since ", 1)[-1].split("\n")[0], one)
        for one in blocks
    }


def back(config: paths.HarnessPaths, name: str) -> Source:
    """Put a rule back that went. It stays then: no look of a program takes it out again."""
    source, there = load(config), archived(config)
    if source is None:
        raise Wrong("the source of the rules isn't on this machine")
    if name not in there:
        raise Wrong(f"nothing in the archive is called {name!r}. It has: {', '.join(there) or 'nothing'}")  # fmt: skip
    block = there[name][1]
    part = block.split("\nFrom: ", 1)[1].split("\n")[0] or NEW
    body = block.split("\n\n", 2)[2].rstrip("\n")
    note = {**_note(_NOTE.findall(body)[0], 1), STAYS: f"brought back on {day()}"}
    new = with_rule(source, part, _NOTE.sub("", body), note, {name})
    keep(config, new, {name: "its older words are back"})
    file = config.config / ARCHIVE
    text = (host.read(file) or b"").decode()
    files.atomic_write(file, "".join(text.rsplit(block, 1)).encode())
    return new


SOON_S, AGAIN_S = 60, 600
"""The second try comes soon, because a machine may only have been busy. After that one asks less often."""


def said(config: paths.HarnessPaths, name: str) -> dict[str, Any]:
    """`here`: what was written on this machine. `brought`: which machine has what, only where the source is."""
    with suppress(HarnessError, OSError):
        return cast(dict[str, Any], files.read_state(config.state / f"rules/{name}.json", default={}))  # fmt: skip
    return {}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def received(config: paths.HarnessPaths, here: Mapping[str, Any]) -> Path | None:
    if not here.get("from") or here.get("own"):
        return None
    return config.state / "rules" / NAME


def again(row: Mapping[str, Any], now: float) -> bool:
    """Whether a machine that didn't take it is asked once more."""
    pause = AGAIN_S if row.get("tries", 0) > 1 else SOON_S
    return bool(row.get("why")) and now - row.get("at", 0) >= pause


@dataclass(frozen=True)
class Watch:
    source: Signature | None
    start: str


def follow(config: paths.HarnessPaths, was: Watch | None, full: bool) -> Watch:
    now = Watch(stamp(config), starting(config))
    if now == was and not full:
        return now
    here = said(config, "here")
    if not now.source:
        copy = received(config, here)
        if (
            not copy
            or not copy.is_file(follow_symlinks=False)
            or not copy.lstat().st_size
        ):
            return now
    refresh = now != was or here.get("start_digest") != digest(now.start.encode())
    if now.source and (refresh or full and _behind(config)):
        migration_view.away("from harness_cli.rules_bring import due; due()")
    elif refresh:
        migration_view.away("from harness_cli.rules_bring import due; due(local=True)")
    return now


def _behind(config: paths.HarnessPaths) -> bool:
    known = said(config, "brought")

    def other(name: str, at: float) -> bool:
        try:
            return Path(name).stat().st_mtime != at
        except OSError:
            return True

    return any(other(*one) for one in known.get("stamps", {}).items()) or any(again(row, time.time()) for row in known.get("to", {}).values())  # fmt: skip


def by_hand(config: paths.HarnessPaths, changed: Iterable[str]) -> str:
    """For whoever has just changed a file that is written from elsewhere: where the source is."""
    here = said(config, "here")
    ours = [one for one in dict.fromkeys(changed) if one in here.get("wrote", {})]
    if not ours:
        return ""
    rules = '`harness rules say "…"` with the person\'s own words puts a rule in its place, for every provider and machine. `harness rules why WORDS` has the reason of one'  # fmt: skip
    other = f"The original is on {here.get('from')}"
    where = rules if ours[0] in here.get("rules", []) else other
    return f"`{ours[0]}` is written by a program, and your change there is gone with the next writing (what stood in it is kept). {where}."  # fmt: skip


_MONTHS: Final = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def over(rule: Rule, today: date) -> bool:
    """Whether its `until` begins with a day that has passed. What it says in other words only a person can judge."""
    text = rule.note.get(UNTIL, "")
    if found := re.match(
        r"(?:the |end of )?(\d{1,2}) ([A-Za-z]{3})[a-z]* (\d{4})", text
    ):
        numbers = found[3], found[2].lower(), found[1]
        if numbers[1] not in _MONTHS:
            return False
        parts = int(numbers[0]), _MONTHS.index(numbers[1]) + 1, int(numbers[2])
    elif found := re.match(r"(\d{4})-(\d\d)-(\d\d)", text):
        parts = int(found[1]), int(found[2]), int(found[3])
    else:
        return False
    try:
        return date(*parts) < today
    except ValueError:
        return False
