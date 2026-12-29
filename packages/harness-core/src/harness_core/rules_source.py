"""The one source of a person's general rules: its form, what each reader gets of it, and how a rule comes in, goes out and comes back.

The source is one Markdown file, private to one machine (`rules.md` in the config folder). Under each rule stands a comment: why
it is there, whose word it was, by what one sees that it is kept, until when it holds, and for whom. No agent ever reads a comment.
What an agent reads is written from here and nowhere else (`written`), so no provider's file is changed by hand.

A rule never gets lost: whatever leaves the source, by whichever way, lies in the archive beside it. A source that can't be read
as a whole is used for nothing. docs/shared-rules.md has the form."""

import hashlib
import os
import re
import stat
import time
from collections.abc import Generator, Iterable, Mapping, Set
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, host, migration_view, neighbours, paths, start_provider
from harness_core.errors import HarnessError

NAME: Final = "rules.md"
ARCHIVE: Final = "rules-archive.md"
END: Final = "<!-- end -->"
"""The last line. A source that was cut off can still be read, and the rules that are missing would be missed by nobody."""
CLAUDE, CODEX, ANTIGRAVITY, LEADS = "claude", "codex", "antigravity", "leads"
PROVIDERS: Final = (CLAUDE, CODEX, ANTIGRAVITY)
WHY, WHOSE, FOR, ON, BUT, UNTIL, STAYS = "why", "whose", "for", "on", "but", "until", "stays"  # fmt: skip
WORDS: Final = (WHY, WHOSE, "seen by", UNTIL, FOR, ON, BUT, STAYS, "corrected")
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

    def here(self, machine: str) -> bool:
        on, but = _names(self.note.get(ON, "")), _names(self.note.get(BUT, ""))
        return machine not in but and (not on or machine in on)

    def meets(self, other: Rule) -> bool:
        """Whether anybody reads both. Whoever leads reads the file of their provider as well."""
        together = self.readers & other.readers
        led = LEADS in self.readers | other.readers
        mine, its = _names(self.note.get(ON, "")), _names(other.note.get(ON, ""))
        same = not mine or not its or bool({*mine} & {*its})
        away = {*mine} and {*mine} <= {*_names(other.note.get(BUT, ""))}
        away = away or {*its} and {*its} <= {*_names(self.note.get(BUT, ""))}
        return (bool(together) or led) and same and not away


@dataclass(frozen=True)
class Source:
    raw: str
    title: str
    rules: tuple[Rule, ...]
    parts: tuple[str, ...]

    def get(self, name: str) -> Rule | None:
        return next((one for one in self.rules if one.name == name), None)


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


def written(source: Source, reader: str, machine: str, leads: Path, start: str) -> str:
    """What this provider reads on this machine, or whoever leads. Empty if there is nothing for them."""
    mine = [one for one in source.rules if reader in one.readers and one.here(machine)]
    if not mine:
        return start + "\n" if start else ""
    if reader == LEADS:
        head = ["# The rules for whoever leads others", "", "They come on top of the general rules, which you have read already."]  # fmt: skip
    else:
        head = [f"# {source.title}", "", f"Written for `{machine}` from one source by `harness rules`. Never change this file."]  # fmt: skip
        if any(LEADS in one.readers and one.here(machine) for one in source.rules):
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


def load(config: paths.HarnessPaths) -> Source | None:
    """The source on this machine. None where it is kept somewhere else, or nowhere."""
    raw = host.read(place(config))
    return None if raw is None else read(raw.decode("utf-8"))


def stamp(config: paths.HarnessPaths) -> tuple[int, int] | None:
    """Whether the source was changed: one question to the disk, for whoever asks all the time."""
    try:
        info = place(config).stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def day(at: float | None = None) -> str:
    return f"{datetime.fromtimestamp(at) if at else datetime.now():%-d %b %Y}"


def lines_of(text: str, note: Mapping[str, str]) -> list[str]:
    """A rule as it stands in the source. What somebody has said can't end the comment, or become a word of it."""

    def safe(one: str) -> str:
        one = re.sub(r"\s+", " ", one).strip()
        return re.sub(r"\s\|\s", " / ", one).replace("-->", "->").replace("<!--", "<-")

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
        _archive(config, old, left, new, gone)
    config.ensure_config_dir(config.config)
    files.atomic_write(place(config), new.raw.encode())


def _left(old: Source, new: Source) -> list[Rule]:
    """Also a rule that has other words now: those may have been somebody's own."""
    there = {one.text for one in new.rules}
    return [one for one in old.rules if one.text not in there]


def vanished(config: paths.HarnessPaths, before: Source, now: Source) -> list[str]:
    """Somebody has changed the source by hand. What they took out goes into the archive all the same."""
    kept = (host.read(config.config / ARCHIVE) or b"").decode()
    new = [one for one in _left(before, now) if one.text not in kept]
    _archive(config, before, new, now, {})
    return [one.name for one in new]


def _archive(config: paths.HarnessPaths, source: Source, out: Iterable[Rule], new: Source, why: Mapping[str, str]) -> None:  # fmt: skip
    file = config.config / ARCHIVE
    text = (host.read(file) or b"").decode()
    more = ""
    for one in out:
        block = "\n".join(lines_of(one.text, own(one, source)))
        usual = "it has other words now" if new.get(one.name) else "taken out by hand"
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
    new = with_rule(without(source, {name}), part, _NOTE.sub("", body), note)
    keep(config, new, {name: "its older words are back"})
    file = config.config / ARCHIVE
    text = (host.read(file) or b"").decode()
    files.atomic_write(file, "".join(text.rsplit(block, 1)).encode())
    return new


SOON_S, AGAIN_S = 60, 600
"""The second try comes soon, because a machine may only have been busy. After that one asks less often."""


def said(config: paths.HarnessPaths, name: str) -> dict[str, Any]:
    """`here`: what was written on this machine. `brought`: which machine has what, only where the source is."""
    return _said(config.state, name)


def _said(state: Path, name: str) -> dict[str, Any]:
    file = state / f"rules/{name}.json"
    with suppress(HarnessError, OSError):
        return cast(dict[str, Any], files.read_state(file, default={}))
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
    source: tuple[int, int] | None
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


CLAUDE_FILES: Final = ("CLAUDE.md", "CLAUDE.local.md")
INSTRUCTIONS: Final = (*CLAUDE_FILES, "AGENTS.md", "GEMINI.md")
ANTIGRAVITY_READS: Final = 24_000
AGENTS_BYTES: Final = 28 * 1024
CONTINUATION: Final = ".agents/rules/agents-md-continued.md"


def too_long(file: Path, root: Path | None = None) -> dict[str, Any] | None:
    if file.name not in INSTRUCTIONS and not (
        file.parts[-3:-1] == (".agents", "rules") and file.name.endswith(".md")
    ):
        return None
    try:
        info = file.stat(follow_symlinks=root is None)
        if not stat.S_ISREG(info.st_mode):
            return None
        size = info.st_size
        unit, limit = "bytes", ANTIGRAVITY_READS
        fix = "Move reference material out of the instructions."
        if file.name in CLAUDE_FILES:
            unit, limit = "lines", 200
        elif file.name == "AGENTS.md" and size > limit:
            if size > AGENTS_BYTES or (file.parent / CONTINUATION).is_file():
                limit = AGENTS_BYTES
            else:
                fix = f"Shorten it or generate `{CONTINUATION}` beside it for Antigravity."
        counts = {"bytes": size}
        if unit == "lines" or (root and size > limit):
            with file.open("rb") as lines:
                counts["lines"] = sum(1 for _ in lines)
        if (count := counts[unit]) <= limit:
            return None
        path = file.relative_to(root) if root else file
        return {
            "path": str(path),
            **counts,
            f"recommended_max_{unit}": limit,
            "message": f"`{path}` has {count:,} {unit}, over the limit of {limit:,} {unit}.",
            "next": fix,
        }
    except OSError, ValueError:
        return None


def by_hand(state: Path, changed: Iterable[str]) -> str:
    """For whoever has just changed a file that is written from elsewhere: where the source is."""
    here = _said(state, "here")
    ours = [one for one in changed if one in here.get("wrote", {})]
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
