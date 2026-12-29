"""What is no longer true in a person's general rules. A program looks once a night, so that no rule outlives its reason.

Four looks ask no model: a file, a command or a word of a command that is gone, an `until` that has passed, a rule of one project
only, the same rule twice. The fifth is one closed question over all rules, after a change and until an answer brings nothing new:
which two say opposite things, or the same in other words?

Nothing is guessed. A line is corrected only if the same content has a new name since the last look, and only what was there at an
earlier look can be gone. What a program can prove takes a rule that isn't the person's own word into the archive. One of theirs is only
named, and so is what a model claims, if the words that it quotes stand there letter by letter. One with `stays` in its comment isn't
looked at. docs/shared-rules.md has the whole."""

import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    everywhere,
    files,
    parity,
    paths,
    radar,
    rules_source,
    sensors,
    threads,
)
from harness_core.ask import Reply, ask
from harness_core.errors import HarnessError
from harness_core.rules_source import STAYS, UNTIL, Rule, Source

type Row = dict[str, Any]
type Helps = Callable[[tuple[str, ...]], tuple[int, str]]
type Asks = Callable[[str, str], Reply]

GONE, OVER, SINGLE, TWICE, AGAINST = "gone", "over", "single", "twice", "against"
TOLD_S: Final = 3 * 86_400
"""So long the doctor says that a rule went. After that it is only in the archive."""
_SPAN: Final = re.compile(r"`([^`\n]+)`")
_PATH: Final = re.compile(r"(?:~|/[\w.@+-]+)(?:/[\w.@+*-]+)+/?")
_WORD: Final = re.compile(r"[a-z][a-z0-9-]*")
_SENTENCE: Final = re.compile(r"(?<=[.!?:;])[\s*)\"]+")
_OF_OPTION: Final = re.compile(r"--?[\w-]+[ =]\{[^}]*\}(?: \[\{[^}]*\} \.\.\.\])?")
_BELOW: Final = re.compile(r"^ {4}([a-z][\w-]*)(?= {2,}|$)", re.M)
_LARGE: Final = 5_000_000
_DENIES: Final = {
    "not",
    "never",
    "no",
    "only",
    "nobody",
    "without",
    "nothing",
    "except",
}


class Finding(NamedTuple):
    kind: str
    rule: Rule
    says: str
    """What is wrong with it, to be read behind "it"."""
    other: str = ""
    """The name of the rule with which it doesn't fit."""
    out: bool = True
    """A program alone may take the rule out, unless it is the person's word."""


@dataclass
class Looked:
    source: Source
    findings: list[Finding] = field(default_factory=list[Finding])
    corrected: list[tuple[str, str, str]] = field(default_factory=list[tuple[str, str, str]])  # fmt: skip
    """Rule, old word, new word."""
    unasked: str = ""
    """Why the fifth question had no answer."""


def _files(rule: Rule) -> Iterator[str]:
    for span in _SPAN.findall(rule.text):
        for word in span.split():
            word = word.strip("\"'(),;:")
            if _PATH.fullmatch(word):
                yield word


def _commands(rule: Rule) -> Iterator[tuple[tuple[str, ...], tuple[str, ...]]]:
    """The commands of the harness in it, each with its options. What is written large or in quotes is somebody's own word."""
    for span in _SPAN.findall(rule.text):
        words = span.removeprefix("uv run ").split()
        if words[:1] != ["harness"]:
            continue
        name = list[str]()
        for word in words[1:]:
            if not _WORD.fullmatch(word):
                break
            name.append(word)
        rest = words[1 : words.index("--")] if "--" in words else words[1:]
        yield tuple(name), tuple(one.split("=")[0] for one in rest if re.match(r"--[a-z]", one))  # fmt: skip


def _programs(rule: Rule) -> Iterator[str]:
    for span in _SPAN.findall(rule.text):
        word = span.split()[0]
        if re.fullmatch(r"[A-Za-z][\w.-]*", word) and word != "harness":
            yield word


def _place(config: paths.HarnessPaths, word: str) -> Path | None:
    """A route or a word for a program can begin like a path. So the first folder of it has to be there."""
    if word.startswith("~/"):
        return config.home / word[2:]
    return Path(word) if Path(*Path(word).parts[:2]).is_dir() else None


def _there(place: Path) -> bool | None:
    try:
        if "*" in str(place):
            return any(Path("/").glob(str(place).strip("/")))
        return place.exists()
    except OSError:
        return None


def _mark(place: Path) -> str:
    """The content of a file, and of a folder the names in it: by that one knows it again under another name."""
    with suppress(OSError):
        if place.is_dir():
            names = sorted(one.name for one in place.iterdir())
            return _sha("\n".join(names)) if len(names) > 1 else ""
        if 40 < place.stat().st_size < _LARGE:
            return hashlib.sha256(place.read_bytes()).hexdigest()[:20]
    return ""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:20]


def _moved(place: Path, mark: str, since: float) -> Path | None:
    """The one place beside it that has got the same content since the last look. A copy that somebody made is no new name."""
    if not mark or not since:
        return None
    at = place
    while not at.parent.is_dir():
        at = at.parent
    rest, found = place.relative_to(at), list[Path]()
    with suppress(OSError):
        for one in at.parent.iterdir():
            new = one / rest if rest.parts else one
            copy = one.name.startswith((".", at.name)) or one.name.endswith(at.name)
            if not copy and one.stat().st_ctime >= since and new.exists() and _mark(new) == mark:  # fmt: skip
                found.append(new)
    return found[0] if len(found) == 1 else None


def helps(words: tuple[str, ...]) -> tuple[int, str]:
    """What this harness says of one of its commands. 2 is a command that it doesn't have."""
    argv = [sys.executable, "-I", "-m", "harness_cli", *words, "--help"]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60, cwd="/", stdin=subprocess.DEVNULL)  # fmt: skip
    except OSError, subprocess.TimeoutExpired:
        return 1, ""
    return done.returncode, done.stdout


def _positional(text: str) -> str:
    """The help in one line, without what an option takes: those words are no commands."""
    return _OF_OPTION.sub(" ", re.sub(r"\s+", " ", text))


def _group(text: str) -> bool:
    """Whether a command has others below it. Only then every word behind it has to be one."""
    return bool(
        _BELOW.search(text) or re.search(r"\{[\w,-]+\} \.\.\.", _positional(text))
    )


def _choices(text: str) -> set[str]:
    """The words that may stand behind a command. Some help names them only in the list of what lies below it."""
    named = {one for some in re.findall(r"\{([\w,-]+)\}", _positional(text)) for one in some.split(",")}  # fmt: skip
    return named | {*_BELOW.findall(text)}


def _named_so(words: tuple[str, ...], text: str) -> str:
    return _sha(re.sub(r"\s+", " ", re.sub(rf"\b{re.escape(words[-1])}\b", "…", text)))


class _Names:
    """What the rules of this machine name, looked up once. `was` is what the last look saw, `now` what the next one gets."""

    def __init__(self, config: paths.HarnessPaths, was: Row, since: float, ask_help: Helps) -> None:  # fmt: skip
        self.config, self.was, self.since = config, was, since
        self.now: Row = {}
        self.help = ask_help

    def gone(self, rule: Rule, here: bool) -> Iterator[tuple[str, str, bool]]:
        """Each word in it that means nothing here, its new name if that is proven, and whether it was there at an earlier look. If
        not, it may be only an example or not there yet. Files and programs only for a rule of this machine (`here`).
        A word in such marks can be anything, so a program counts as gone only if it was one at an earlier look."""
        for word in dict.fromkeys(_files(rule)) if here else ():
            if (place := _place(self.config, word)) and (there := _there(place)) is not None:  # fmt: skip
                if there:
                    self.now[word] = _mark(place) if "*" not in word else ""
                    continue
                mark = self.was.get(word, "")
                if new := _moved(place, mark, self.since):
                    home = word.startswith("~/")
                    self.now[(name := f"~/{new.relative_to(self.config.home)}" if home else str(new))] = mark  # fmt: skip
                    yield word, name, True
                else:
                    self.now |= {word: mark} if word in self.was else {}
                    yield word, "", word in self.was
        for word in dict.fromkeys(_programs(rule)) if here else ():
            if shutil.which(word, path=everywhere.search_path(self.config)):
                self.now[f"program {word}"] = True
            elif self.was.get(f"program {word}"):
                self.now[f"program {word}"] = True
                yield word, "", True
        for word in dict.fromkeys(re.findall(r"`(arch\.\w+)`", rule.text)):
            if self._knows(f"check {word}", word in sensors.ALL_RULES):
                continue
            yield word, "", f"check {word}" in self.was
        for words, options in dict.fromkeys(_commands(rule)):
            yield from self._command(words, options)

    def _knows(self, what: str, there: bool) -> bool:
        if there or what in self.was:
            self.now[what] = True
        return there

    def _command(self, words: tuple[str, ...], options: tuple[str, ...]) -> Iterator[tuple[str, str, bool]]:  # fmt: skip
        """Never asks a command with somebody's own word in it for its help: some would run it."""
        text = ""
        for size in range(1, len(words) + 1):
            part = words[:size]
            shown = " ".join(("harness", *part))
            seen = shown in self.was
            known = _choices(text) | {*self.was.get(f"words of {' '.join(('harness', *part[:-1]))}", [])}  # fmt: skip
            if size > 1 and part[-1] not in known and not _group(text):
                words = part[:-1]
                break
            code, text = self.help(part)
            if code == 2:
                mark = self.was.get(shown, "")
                new = self._called(part, mark)
                self.now |= {" ".join(("harness", *new)) if new else shown: mark} if seen else {}  # fmt: skip
                yield shown, " ".join(("harness", *new)) if new else "", seen
                return
            if code:
                return
            self.now[shown] = _named_so(part, text)
            self.now[f"words of {shown}"] = sorted(_choices(text))
        shown = " ".join(("harness", *words))
        for one in options if words else ():
            if not self._knows(f"{shown} … {one}", bool(re.search(rf"{re.escape(one)}\b", text))):  # fmt: skip
                yield f"{shown} … {one}", "", f"{shown} … {one}" in self.was

    def _called(self, words: tuple[str, ...], mark: str) -> tuple[str, ...] | None:
        up = words[:-1]
        beside = _choices(self.help(up)[1])
        new = beside - {*self.was.get(f"words of {' '.join(('harness', *up))}", [])}
        same = [one for one in new if mark and self.help((*up, one))[0] == 0 and _named_so((*up, one), self.help((*up, one))[1]) == mark]  # fmt: skip
        return (*up, same[0]) if len(same) == 1 else None


def _once(ask_help: Helps, wanted: set[tuple[str, ...]]) -> Helps:
    """Each question to a program once, and several beside each other."""
    known = dict[tuple[str, ...], tuple[int, str]]()
    with ThreadPoolExecutor(4) as pool:
        known |= zip(wanted, pool.map(ask_help, wanted), strict=True)

    def one(words: tuple[str, ...]) -> tuple[int, str]:
        if words not in known:
            known[words] = ask_help(words)
        return known[words]

    return one


def projects(config: paths.HarnessPaths) -> dict[Path, set[str]]:
    """The projects of this machine, and what each is called. A name that is only a word (`backend`), a program or a skill is none:
    a rule that has it means something else."""
    out = dict[Path, set[str]]()
    tools = {_flat(one.name) for one in (config.home / ".claude/skills").glob("*")}
    tools |= {"claude", "codex", "antigravity", "gemini", "harness", "agentharness"}
    for _, at in threads.for_work()[0]:
        folder = Path(at)
        if not folder.is_dir():
            continue
        with suppress(HarnessError, OSError):
            folder = radar.canonical_workspace(folder)
        names = {folder.name}
        with suppress(HarnessError, OSError):
            names |= {one.name for one in parity.members(folder)}
        out[folder] = {flat for one in names if re.search(r"[A-Z0-9_-]", one) and len(flat := _flat(one)) > 3 and flat not in tools and not shutil.which(one, path=everywhere.search_path(config))}  # fmt: skip
    return {folder: names for folder, names in out.items() if names}


def _flat(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _meant(text: str, known: Mapping[Path, set[str]]) -> dict[Path, str]:
    """The projects that a text names, each with the words for it."""
    words = re.findall(r"\w[\w-]*", _SPAN.sub(" ", text))
    out = dict[Path, str]()
    for at in range(len(words)):
        for size in (1, 2, 3):
            said = " ".join(words[at : at + size])
            if not re.search(r"[A-Z0-9_-]", said):
                continue
            for folder, names in known.items():
                if _flat(said) in names:
                    out.setdefault(folder, said)
    return out


def _sentences(rule: Rule) -> list[frozenset[str]]:
    said = _SENTENCE.split(rule.text.removeprefix("- "))
    return [words for one in said if len(words := frozenset(re.findall(r"[\w./~-]+", one.lower()))) > 5]  # fmt: skip


def _alike(one: frozenset[str], other: frozenset[str]) -> bool:
    return len(one & other) >= 0.8 * len(one | other) and one & _DENIES == other & _DENIES  # fmt: skip


def _twice(source: Source) -> Iterator[Finding]:
    """Of two rules the one that isn't the person's word goes, and only if the other one says all of it."""
    said = [(one, _sentences(one)) for one in source.rules]
    for at, (later, its) in enumerate(said):
        for first, there in said[:at]:
            if not first.meets(later) or not any(_alike(a, b) for a in its for b in there):  # fmt: skip
                continue
            goes, stays, whole = (first, later, its) if later.theirs and not first.theirs else (later, first, there)  # fmt: skip
            all_ = all(any(_alike(a, b) for b in whole) for a in _sentences(goes))
            yield Finding(
                TWICE, goes, f"says the same as {_quoted(stays)}", stays.name, all_
            )


_QUESTION: Final = """You check a set of standing rules that an AI coding agent gets at every step. Your only job: find pairs of rules that contradict each other, and pairs that say the same twice.

Two rules contradict each other only if there is an ordinary situation in which both apply to the same agent, and doing what the one says means breaking what the other says.

These are NOT contradictions:
- one rule is the exception, the narrower case or the detail of the other, or names it itself;
- the rules are about different things, different kinds of agent, different machines or different moments;
- one says more than the other, or says the same in other words;
- one names a preference, and the other a limit that leaves room for it.

Two rules say the same twice if what the one asks for is asked for by the other already, so that one of them could go and at most a few of its words would have to move into the other. Rules that only touch the same subject, or that are for different moments, don't.

Go through the rules one by one and hold each against all others: levels, numbers, who may do something, when something has to be asked, what is never done. The two rules of a pair can stand far apart.

Each rule has a name in square brackets. (leads) behind it means that only an agent who leads others reads it, together with all other rules.

Answer with JSON only: {"pairs": [{"kind": "opposite" or "same", "a": NAME, "b": NAME, "a_says": WORDS, "b_says": WORDS, "case": ONE SENTENCE}]}
a_says and b_says are the words that clash or that say the same, copied from the rules letter by letter. "case" is the ordinary situation. Most sets have none or very few: with none answer {"pairs": []}."""


def question(source: Source) -> str:
    rows = [f"[{one.name}]{' (leads)' if rules_source.LEADS in one.readers else ''} {one.text.removeprefix('- ')}" for one in source.rules]  # fmt: skip
    return "\n\n".join(rows)


def _asks(system: str, text: str) -> Reply:
    return ask(system, text, limit_s=200)


def _plain(text: str) -> str:
    """Without the marks for bold and code, which a quote may leave out."""
    return re.sub(r"\s+", " ", re.sub(r"[*`]", "", text)).strip(" .\"'“”")


def _clashes(source: Source, pairs: object) -> Iterator[tuple[Row, Finding]]:
    """Only pairs of rules that somebody reads both of, and whose quoted words stand there.
    A model only claims it, so nothing goes by that alone."""
    for row in cast(list[object], pairs) if isinstance(pairs, list) else []:
        if not isinstance(row, dict):
            continue
        said = cast(Row, row)
        a, b = source.get(str(said.get("a"))), source.get(str(said.get("b")))
        if not a or not b or a == b or not a.meets(b):
            continue
        words = [_plain(str(said.get(one) or "")) for one in ("a_says", "b_says")]
        if not all(one and one in _plain(rule.text) for one, rule in zip(words, (a, b), strict=True)):  # fmt: skip
            continue
        goes, stays, mine, its = (a, b, *words) if b.theirs and not a.theirs else (b, a, words[1], words[0])  # fmt: skip
        same = said.get("kind") == "same"
        says = f"says {'the same as' if same else 'the opposite of'} {_quoted(stays)}: “{_short(mine)}” and “{_short(its)}”"  # fmt: skip
        yield said, Finding(TWICE if same else AGAINST, goes, says, stays.name, out=False)  # fmt: skip


def _short(words: str) -> str:
    return words if len(words) < 90 else f"{words[:88]}…"


def _file(config: paths.HarnessPaths) -> Path:
    return config.state / "rules" / "look.json"


def _known(config: paths.HarnessPaths) -> Row:
    with suppress(HarnessError, OSError):
        return cast(Row, files.read_state(_file(config), default={}))
    return {}


def look(config: paths.HarnessPaths, source: Source, was: Row, now: Row, *, ask_help: Helps = helps, asks: Asks | None = _asks) -> Looked:  # fmt: skip
    """All five looks. `now` gets what the next one has to know. Nothing is written."""
    me = rules_source.me(config)
    done = Looked(source)
    wanted = {words[:1] for one in source.rules for words, _ in _commands(one) if words}
    names = _Names(config, was.get("names", {}), was.get("at", 0), _once(ask_help, wanted))  # fmt: skip
    for rule in source.rules:
        gone, never, text = list[str](), list[str](), rule.text
        for word, new, seen in names.gone(rule, rule.here(me)):
            if new:
                text = re.sub(rf"{re.escape(word)}(?![\w/.-]*\w)", lambda _, new=new: new, text)  # fmt: skip
                done.corrected.append((rule.name, word, new))
            else:
                (gone if seen else never).append(f"`{word}`")
        if text != rule.text:
            old = ", ".join(word for name, word, _ in done.corrected if name == rule.name)  # fmt: skip
            done.source = rules_source.changed(done.source, rule.name, text, {"corrected": f"{rules_source.day()}, was {old}"})  # fmt: skip
        if gone:
            done.findings.append(Finding(GONE, rule, f"names {', '.join(gone)}, and that is gone"))  # fmt: skip
        if never:
            done.findings.append(Finding(GONE, rule, f"names {', '.join(never)}, and there is no such thing here", out=False))  # fmt: skip
    now["names"] = names.now
    known = projects(config)
    for rule in source.rules:
        if rules_source.over(rule, date.today()):
            done.findings.append(Finding(OVER, rule, f"held until {rule.note[UNTIL]}"))
        if len(found := _meant(rule.text, known)) == 1:
            [name] = found.values()
            about = rule.text.startswith("- **") and name in rule.text.split("**")[1]
            done.findings.append(Finding(SINGLE, rule, f"{'is about' if about else 'names'} one project only ({name})", out=about))  # fmt: skip
    done.findings += _twice(source)
    known_ = {frozenset((one.rule.name, one.other)) for one in done.findings if one.other}  # fmt: skip
    done.findings += [one for one in _pairs(source, was, now, asks, done) if frozenset((one.rule.name, one.other)) not in known_]  # fmt: skip
    stay = {one.name for one in source.rules if STAYS in one.note}
    done.findings = [one for one in done.findings if not stay & {one.rule.name, one.other}]  # fmt: skip
    return done


def _pairs(source: Source, was: Row, now: Row, asks: Asks | None, done: Looked) -> list[Finding]:  # fmt: skip
    """One answer never has all of them. An earlier one holds as long as both rules say it, and what brought something new is asked again."""
    text = question(source)
    now |= {key: was[key] for key in ("asked", "pairs", "unasked") if key in was}
    before, asked = was.get("pairs", []), _sha(_QUESTION + text)
    answered = False
    if asks and asked != was.get("asked"):
        reply = asks(_QUESTION, text)
        if reply.answer is None or not isinstance(reply.answer.get("pairs"), list):
            done.unasked = reply.why or "a broken answer"
            now["unasked"] = was.get("unasked") or time.time()
        else:
            answered = True
            now |= {"pairs": [*before, *reply.answer["pairs"]], "unasked": 0}
    found = {frozenset((one.rule.name, one.other)): (row, one) for row, one in _clashes(source, now.get("pairs"))}  # fmt: skip
    now["pairs"] = [row for row, _ in found.values()]
    if answered:
        old = {frozenset((row["a"], row["b"])) for row in before}
        now["asked"] = asked if found.keys() <= old else ""
    return [one for _, one in found.values()]


def nightly(config: paths.HarnessPaths, *, dry: bool = False, ask_help: Helps = helps, asks: Asks | None = _asks) -> list[str]:  # fmt: skip
    """Once a night, only where the source is. It says what it found, also what `harness doctor` says from now on. A `dry`
    one writes nothing and asks no model. Whoever says a rule doesn't wait for the model: the turn is taken only for the writing."""
    source = rules_source.load(config)
    if source is None:
        return []
    was, began = _known(config), time.time()
    now: Row = {"at": began}
    done = look(config, source, was, now, ask_help=ask_help, asks=None if dry else asks)  # fmt: skip
    out = {one.rule.name: one.says for one in done.findings if one.out and not one.rule.theirs}  # fmt: skip
    open_ = [_open(one) for one in done.findings if not {one.rule.name, one.other} & out.keys()]  # fmt: skip
    went = [row for row in was.get("out", []) if began - row[2] < TOLD_S]
    went += [[name, f"The general rule {_quoted(source.get(name))} went into the archive: it {says}.", began] for name, says in out.items()]  # fmt: skip
    fixed = [row for row in was.get("corrected", []) if began - row[1] < TOLD_S]
    fixed += [[f"In the general rule {_quoted(source.get(name))} `{old}` is called `{new}` now, as the file or command itself.", began] for name, old, new in done.corrected]  # fmt: skip
    now |= {"open": open_, "out": went, "corrected": fixed}
    if not dry:
        with rules_source.turn(config):
            if (there := rules_source.load(config)) is None or there.raw != source.raw:
                return ["Somebody has changed the rules meanwhile, so nothing was written. The next look sees the new ones."]  # fmt: skip
            new = rules_source.without(done.source, out.keys())
            if new.raw != source.raw:
                why = {name: f"`{old}` is called `{new_}` now" for name, old, new_ in done.corrected}  # fmt: skip
                rules_source.keep(config, new, why | {name: f"it {says}" for name, says in out.items()})  # fmt: skip
            files.atomic_write(_file(config), json.dumps(now, indent=1).encode())
    lines = [row[1] for row in open_] + [text for _, text, at in went if at == began]
    lines += [row[0] for row in fixed if row[1] == began]
    return lines + ([f"Which rules say opposite things or the same wasn't answered: {done.unasked}."] if done.unasked else [])  # fmt: skip


def _open(one: Finding) -> list[Any]:
    """What only a person or the lead can settle. Those of one kind have one code, so on a desk they are one line."""
    whose = "The person's own general rule" if one.rule.theirs else "The general rule"
    step = f'Which holds: harness rules say "…" --replaces {one.rule.name}. If all stays as it is, write `stays: why` into its comment.'  # fmt: skip
    return [f"rules.{one.kind}", f"{whose} {_quoted(one.rule)} {one.says}.", step, [one.rule.name, *([one.other] if one.other else [])]]  # fmt: skip


def _quoted(rule: Rule | None) -> str:
    if rule is None:
        return ""
    lead = re.match(r"- \*\*(.+?)\*\*", rule.text, re.S)
    words = " ".join((lead[1] if lead else rule.text[2:]).split()).rstrip(".:")
    return f"“{words if len(words) < 60 else f'{words[:58]}…'}”"


def _holds(source: Source, was: Row, code: str, text: str, names: list[str]) -> bool:
    """Whether a finding of the last night is still one. The rule can be gone or have other words by now, or say `stays`. Of several words that
    mean nothing here one is enough. What has new words is looked at the next night."""
    rules = [one for name in names if (one := source.get(name))]
    if len(rules) < len(names) or any(STAYS in one.note for one in rules):
        return False
    if len(rules) > 1:
        pairs = [row for row in was.get("pairs", []) if {row["a"], row["b"]} == {*names}]  # fmt: skip
        return any(_clashes(source, pairs)) or any(_twice(replace(source, rules=tuple(rules))))  # fmt: skip
    rule, about = rules[0], text.rpartition("”")[2]
    if code == f"rules.{OVER}":
        return rules_source.over(rule, date.today())
    if code == f"rules.{SINGLE}":
        name = about.rpartition("(")[2].rstrip(").")
        return bool(_meant(rule.text, {Path(name): {_flat(name)}}))
    words = [word.split(" … ") for word in _SPAN.findall(about)]
    return any(all(_plain(part) in _plain(rule.text) for part in word) for word in words)  # fmt: skip


def said(config: paths.HarnessPaths) -> list[tuple[str, str, str]]:
    """What is open, for `harness doctor`: a code, a sentence, and what to do."""
    was, now = _known(config), time.time()
    source = rules_source.load(config)
    there = {one.name for one in source.rules} if source else set[str]()
    out = [(code, text, step) for code, text, step, names in was.get("open", []) if source and _holds(source, was, code, text, names)]  # fmt: skip
    out += [(f"rules.out.{name}", text, f"Bring it back: harness rules back {name}") for name, text, at in was.get("out", []) if now - at < TOLD_S and name not in there]  # fmt: skip
    if (since := was.get("unasked")) and now - since > TOLD_S:
        out.append(("rules.unasked", "No model has answered for three nights which general rules say opposite things or the same.", "harness rules night says why."))  # fmt: skip
    return out


def corrected(config: paths.HarnessPaths) -> list[str]:
    return [text for text, _ in _known(config).get("corrected", [])]
