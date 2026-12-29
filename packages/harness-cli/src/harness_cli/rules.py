"""`harness rules`: a person's general rules, one source for every provider and every machine, each rule with its reason.

A person changes a rule by saying it. An agent that hears one calls `harness rules say` with their words, on whichever machine."""

import argparse
import io
import re
import shlex
import sys
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from datetime import date
from typing import Any, Final, cast

from harness_core import (
    everywhere,
    history_find,
    machines,
    migration_view,
    paths,
    rules_look,
    rules_source,
)
from harness_core.ask import ask
from harness_core.errors import HarnessError, render
from harness_core.rules_source import (  # fmt: skip
    ALL,
    FOR,
    LEADS,
    OF_ALL,
    ON,
    PROVIDERS,
    UNTIL,
    WHOSE,
    WHY,
    Rule,
    Source,
    Wrong,
)

from . import rules_bring

_NONE: Final = (
    "Nobody keeps general rules here. docs/shared-rules.md says how one begins."
)
_AT_THE_SOURCE: Final = ("say", "back", "night", "bring")
_SORTS: Final = """A person has said how agents should work from now on. You sort that into their standing rules. You decide nothing yourself and add nothing.

You get their words, the parts of the rules, and every rule with its name in square brackets.

Answer with JSON only: {"rule": TEXT, "in": PART, "replaces": [NAMES], "for": TEXT, "why": TEXT, "until": TEXT}

rule: what an agent has to do, in one or two plain English sentences. It begins with its subject in bold, as the others do: **Subject.** Then the rule. No quotes, no dates, no history, no name of the person.
in: the part where it belongs, letter by letter as given, without what stands in brackets behind it. A part that only some machines or only some readers get is right only for a rule that nobody else needs. So a rule about one machine that agents elsewhere have to keep as well doesn't belong there.
replaces: the names of the rules that no longer hold because of these words. Mostly none or one. A rule that only touches the same subject and can be kept beside the new one is not replaced. If you replace a rule, "rule" also keeps everything of it that the words don't change, and then it may be longer than two sentences.
for: "leads" if it only concerns whoever leads other agents, a provider (claude, codex, antigravity) if it only concerns that one, otherwise "".
why: the reason, only if the words give one, otherwise "".
until: the day on which it ends (such as 3 Jan 2027), only if the words name one, otherwise ""."""


def main(argv: Sequence[str] | None = None, *, typed: str = "") -> int:
    """`typed`: when a person typed the words, if another machine has found them."""
    parser = argparse.ArgumentParser(prog="harness rules", description=(__doc__ or "").split("\n\n")[0].replace("`", ""))  # fmt: skip
    does = parser.add_subparsers(
        dest="does", metavar="{status,show,why,say,back,bring,night}"
    )
    does.add_parser("status", help="how many there are, and whether every machine has them. The same without a word")  # fmt: skip
    show = does.add_parser("show", help="what one provider reads, or whoever leads")
    show.add_argument("--for", dest="reader", choices=(*PROVIDERS, LEADS), default=PROVIDERS[0])  # fmt: skip
    show.add_argument("--on", metavar="MACHINE", help="as it is on another machine")
    why = does.add_parser("why", help="the reason of a rule, whose word it was and when, also of one that is gone, and of what a list of settings takes away here")  # fmt: skip
    why.add_argument("words", nargs="+", help="words that stand in it")
    say = does.add_parser("say", help="a person has said a new rule, or a rule anew: put it in its place")  # fmt: skip
    say.add_argument("words", help="what they said, letter by letter as they typed it")
    say.add_argument("--rule", metavar="TEXT", help="the rule itself, if you know better than the program how to say it")  # fmt: skip
    say.add_argument("--in", dest="part", metavar="PART", help="the part where it belongs. In another part than the older one it is for whom that part is")  # fmt: skip
    say.add_argument("--replaces", action="append", metavar="NAME", help="the rule that no longer holds because of it")  # fmt: skip
    say.add_argument("--for", dest="reader", metavar="WHOM", help=f"only for one: {', '.join((*PROVIDERS, LEADS))}. {ALL}: for everybody, also if the older one wasn't")  # fmt: skip
    say.add_argument(
        "--on",
        metavar="MACHINE",
        help=f"only on this machine. {ALL}: on every one, also if the older one wasn't",
    )
    say.add_argument("--why", metavar="TEXT", help="the reason, if they gave one")
    say.add_argument("--until", metavar="DAY", help="the last day it holds, for the nightly review. An owner's rule stays until they end it")  # fmt: skip
    say.add_argument("--dry-run", action="store_true", help="show it and change nothing")  # fmt: skip
    back = does.add_parser("back", help="bring a rule back from the archive")
    back.add_argument("name", nargs="?", help="without one: what lies there")
    bring = does.add_parser("bring", help="write the files here and bring them to the machines now. It also happens by itself")  # fmt: skip
    bring.add_argument("machine", nargs="*")
    night = does.add_parser("night", help="look now for rules that are no longer true, as every night")  # fmt: skip
    night.add_argument("--dry-run", action="store_true", help="change nothing, and ask no model")  # fmt: skip
    given = [*(sys.argv[2:] if argv is None else argv)]
    args = parser.parse_args(given)
    config = paths.resolve()
    try:
        return _does(config, args, given, typed)
    except (Wrong, HarnessError, OSError) as exc:
        print(render(exc) if isinstance(exc, HarnessError) else f"It didn't work: {exc}.", file=sys.stderr)  # fmt: skip
        return 1


def _does(config: paths.HarnessPaths, args: argparse.Namespace, given: list[str], typed: str) -> int:  # fmt: skip
    found = rules_bring.source(config)
    own = rules_bring.own(config)
    if args.does == "why":
        return _why(config, found[0] if found else None, " ".join(args.words))
    if found is None and not (own and args.does in _AT_THE_SOURCE):
        print("\n".join(one.message for one in rules_bring.checks(config, ever=True)) or _NONE)  # fmt: skip
        return int(args.does not in (None, "status"))
    if args.does in _AT_THE_SOURCE and rules_source.load(config) is None:
        return _there(
            config, given, (_typed(args.words) or "") if args.does == "say" else ""
        )
    assert found
    source, me = found
    match args.does:
        case "show":
            print(rules_source.written(source, args.reader, args.on or me, rules_bring.leads_shown(config), rules_source.starting(config)), end="")  # fmt: skip
        case "say":
            return _say(config, args, typed or _typed(args.words))
        case "back":
            return _back(config, args.name)
        case "bring":
            return _bring(config, args.machine)
        case "night":
            lines = rules_look.nightly(config, dry=args.dry_run)
            print("\n".join(lines) or "Every rule still holds, as far as a program can see.")  # fmt: skip
            _away(args.dry_run)
        case _:
            _status(config, source, me)
    return 0


def quiet(argv: Sequence[str], typed: str) -> tuple[int, str]:
    """The same for a machine that asks: what it would have printed, in one text."""
    out = io.StringIO()
    code = 1
    with redirect_stdout(out), redirect_stderr(out), suppress(SystemExit):
        code = main(argv, typed=typed)
    return code, out.getvalue()


def _there(config: paths.HarnessPaths, given: list[str], typed: str) -> int:
    """The source is on another machine, and whatever changes it happens there."""
    name = rules_bring.comes_from(config)
    known = machines.load(config)
    there = machines.reach(known.get(name) or {"ssh": name, "folder": "~", "python": "python3", "uv": "uv"})  # fmt: skip
    answer, why = rules_bring.ask(there, {"say": given, "typed": typed})
    if why or answer.get("why"):
        raise Wrong(f"the rules are kept on {name}, and it didn't take this ({why or answer['why']}). Nothing was changed. Try it again, or run it there: harness rules {shlex.join(given)}")  # fmt: skip
    print(answer["text"], end="")
    return int(answer["code"])


def _away(dry: bool = False) -> None:
    """The listener sees a change as well. So this is only for a machine where it doesn't run."""
    if not dry:
        migration_view.away("from harness_cli.rules_bring import due; due()")


def _typed(words: str) -> str | None:
    """When the person typed these words, on any machine. Empty if nobody did, and None if there is no list of what they typed."""
    pieces = [one.strip() for one in re.split(r"…|\.\.\.", words) if one.strip()]
    try:
        hits = history_find.find(pieces, owner=True, limit=1).hits if pieces else []
    except HarnessError, OSError, ValueError:
        return None
    return f"{date.fromisoformat(hits[0].day):%-d %b %Y} {hits[0].clock[:5]}" if hits else ""  # fmt: skip


def _say(config: paths.HarnessPaths, args: argparse.Namespace, typed: str | None) -> int:  # fmt: skip
    names, why = cast(list[str], args.replaces or []), ""
    machine = [one.strip() for one in (args.on or "").split(",") if one.strip()]

    def checked() -> Source:
        source = rules_source.load(config)
        if source is None:
            raise Wrong("the source of the rules is no longer here")
        for name in names:
            if not source.get(name):
                raise Wrong(f"no rule is called {name!r}. harness rules why WORDS names them")  # fmt: skip
        if args.part and args.part not in source.parts:
            raise Wrong(f"no part is called {args.part!r}. There are: {', '.join(source.parts)}")  # fmt: skip
        known = {rules_source.me(config), *machines.load(config)}
        if odd := {*machine} - known if machine != [ALL] else set[str]():
            raise Wrong(f"no machine is called {min(odd)!r}. There are: {', '.join(sorted(known))}. {ALL} stands alone")  # fmt: skip
        return source

    got: dict[str, Any] = {}
    asked = None
    if not (args.rule and (args.part or names)):
        asked = checked()
        got, why = _sorted(asked, args.words)
    with rules_source.turn(config):
        source = checked()
        if asked and source.raw != asked.raw:
            raise Wrong(
                "the rules changed while the model was sorting. Nothing was written. Run the command again"
            )
        text = args.rule or got.get("rule") or args.words
        names = names or got.get("replaces", [])
        old = [rule for name in names if (rule := source.get(name))]
        if typed == "" and (theirs := [one.name for one in old if one.theirs]):
            raise Wrong(f"{theirs[0]} is the person's own word, and these words weren't found among what they have typed. Only their own words end it: give them letter by letter, with … for what you leave out")  # fmt: skip
        part = args.part or (old[0].part if old else got.get("in", rules_source.NEW))
        today = rules_source.day()
        whose = f"the owner, {typed}" if typed else f"an agent, {today}, for the words" if typed == "" else f"the owner, {today}, as an agent has heard it"  # fmt: skip
        note = {
            WHY: args.why or got.get("why") or "not said",
            WHOSE: f"{whose}: “{args.words}”",
            UNTIL: args.until or got.get("until") or "",
            FOR: args.reader or got.get("for") or "",
            ON: ", ".join(machine),
        }
        new, rule = rules_source.put(source, part, text, {k: v for k, v in note.items() if v}, [one.name for one in old])  # fmt: skip
        if not args.dry_run:
            rules_source.keep(config, new, {one.name: f"{rule.name} holds in its place" for one in old})  # fmt: skip
    _shows(rule, old, args.dry_run)
    if (other := got.get("in", part)) != part and not args.part:
        print(f"\nIt stays in the part of the older one. By the words alone it would belong under {other}: --in {shlex.quote(other)}")  # fmt: skip
    if why:
        print(f"\nNo model could sort it in ({why}), so it stands as they said it, under {part}. Say where it belongs: harness rules say WORDS --rule TEXT --in PART --replaces {rule.name}")  # fmt: skip
    if typed is None:
        print("\nThere is no list of what the person types here (`harness history`), so nobody has checked whether these are their words.")  # fmt: skip
    if typed == "":
        print("\nThese words weren't found among what the person has typed. So it counts as a rule of ours, and a program may take it out again when it is no longer true. If they did type it, say it once more with their own words, letter by letter.")  # fmt: skip
    _away(args.dry_run)
    return 0


def _shows(rule: Rule, old: Sequence[Rule], dry: bool) -> None:
    is_, was = rules_source.whom(rule.note), rules_source.whom(old[0].note) if old else ""  # fmt: skip
    print(f"{'It would stand' if dry else 'Now it stands'} under {rule.part}, as {rule.name}:\n\n{_whole(rule)}")  # fmt: skip
    if is_ != was and old:
        print(f"\nThe older one was {was or 'for everybody'}, and this one is {is_ or 'for everybody'}. Say it with --for and --on if that isn't meant.")  # fmt: skip
    elif is_ and old:
        print(f"\nIt is {is_}, as the older one was. For everybody: --for {ALL} --on {ALL}.")  # fmt: skip
    for one in old:
        print(f"\nIn place of {one.name}, which is in the archive{' then' if dry else ''}:\n\n{_whole(one)}")  # fmt: skip
    if not dry:
        print(f"\nEvery machine gets it within a minute. Read both. If something of the old one is missing, or it isn't what they meant: harness rules say WORDS --rule TEXT --replaces {rule.name}")  # fmt: skip


def _whole(rule: Rule) -> str:
    return "\n".join([rule.text, *(f"  {word}: {rule.note[word]}" for word in rules_source.WORDS if rule.note.get(word))])  # fmt: skip


def _sorted(source: Source, words: str) -> tuple[dict[str, Any], str]:
    """Where it belongs, from one closed question. What isn't there or can't be is no answer."""
    rules = "\n\n".join(f"[{one.name}] in {one.part}: {one.text.removeprefix('- ')}" for one in source.rules)  # fmt: skip
    parts = "\n".join(f"{one}{_only(source, one)}" for one in source.parts)
    reply = ask(_SORTS, f"Their words:\n{words}\n\nThe parts:\n{parts}\n\nThe rules:\n\n{rules}", effort="high", limit_s=150)  # fmt: skip
    if (got := reply.answer) is None:
        return {}, reply.why
    text, part, names = got.get("rule"), got.get("in"), got.get("replaces")
    if not isinstance(text, str) or not text.strip() or part not in source.parts or not isinstance(names, list):  # fmt: skip
        return {}, "a broken answer"
    names = cast(list[object], names)
    if any(not isinstance(one, str) or not source.get(one) for one in names) or len(names) > 3:  # fmt: skip
        return {}, "it names a rule that isn't there"
    if got.get("for") not in ("", None, LEADS, *PROVIDERS):
        got["for"] = ""
    if any(not isinstance(got.get(one) or "", str) for one in ("why", "until")):
        return {}, "a broken answer"
    return got, ""


def _only(source: Source, part: str) -> str:
    """For whom a part is as a whole, by the comment under its heading."""
    said = [rules_source.whom({word: one.note[word] for word in OF_ALL if word in one.note and word not in rules_source.own(one, source)}) for one in source.rules if one.part == part]  # fmt: skip
    return f" ({', '.join(dict.fromkeys(filter(None, said)))})" if any(said) else ""


def _status(config: paths.HarnessPaths, source: Source, me: str) -> None:
    here = rules_source.load(config) is not None
    where = rules_source.place(config) if here else f"kept on {rules_bring.comes_from(config)}, and this is a copy"  # fmt: skip
    print(f"{len(source.rules)} general rules: {where}")
    leads = rules_bring.leads_shown(config)
    start = rules_source.starting(config)
    sizes = ((one, len(rules_source.written(source, one, me, leads, start).encode())) for one in (*PROVIDERS, LEADS))  # fmt: skip
    print("What each reads here: " + ", ".join(f"{one} {size:,} bytes" for one, size in sizes))  # fmt: skip
    for one in rules_bring.checks(config, ever=True):
        print(f"{'  ' if one.state == 'ok' or one.note else '! '}{one.message} {one.next}".rstrip())  # fmt: skip
    for text in rules_look.corrected(config):
        print(f"  {text}")


def _why(config: paths.HarnessPaths, source: Source | None, words: str) -> int:
    rules, lists = source.rules if source else (), everywhere.reasons(config, words.split())  # fmt: skip
    asked = [one.casefold() for one in words.split()]

    def meant(text: str) -> bool:
        return all(one in text.casefold() for one in asked)

    found = [one for one in rules if meant(f"{one.name} {one.text}")]
    found = found or [one for one in rules if meant(f"{one.text} {[*one.note.values()]}")]  # fmt: skip
    gone = [(name, why, block) for name, (why, block) in rules_source.archived(config).items() if meant(block)]  # fmt: skip
    for text in lists.values():
        print(f"{text}\n")
    for one in found[:8]:
        print(f"{one.name}, in {one.part}\n\n{_whole(one)}\n")
    for name, why, _ in gone[:8]:
        print(f"{name}: no longer a rule since {why}\n")
    if (rest := len(found[8:]) + len(gone[8:])) > 0:
        print(f"And {rest} more. Name more words.")
    if none := not found and not gone and not lists:
        print("No general rule has these words.")
    return int(none)


def _back(config: paths.HarnessPaths, name: str | None) -> int:
    if not name:
        rows = rules_source.archived(config)
        print("\n".join(f"{one}: out since {why}" for one, (why, _) in rows.items()) or "Nothing has gone out.")  # fmt: skip
        return 0
    with rules_source.turn(config):
        rule = rules_source.back(config, name).get(name)
    assert rule
    print(f"Back under {rule.part}:\n\n{_whole(rule)}")
    _away()
    return 0


def _bring(config: paths.HarnessPaths, only: list[str]) -> int:
    for file in rules_bring.write(config):
        print(f"Written: {file}")
    answers = rules_bring.bring(config, only)
    for name, why in answers.items():
        print(f"{name}: {why or 'has them'}")
    return int(any(answers.values()))
