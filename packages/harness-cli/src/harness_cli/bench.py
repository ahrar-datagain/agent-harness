import argparse
import json
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from harness_core import paths, screen, words
from harness_core.errors import HarnessError

_WHY = {
    "bench_no_words": "Nobody knows yet what a person has typed on this machine. The list is made after the first night of `harness history`.",
    "bench_no_part": "There is no such function. Name it as module:function, or as path/to/file.py:function.",
    "bench_no_moments": "There is no moment for this. Run `harness bench collect` and `harness bench label` first. For the second sample "
    "other trials may have used up all there are, under whatever name: new ones come with each day of work.",
    "bench_no_trial": "There is no such trial. `harness bench try PART` makes one.",
    "bench_no_since": "Say when this part was switched on: --since 2026-12-27",
    "bench_for_all": "This part divided the threads only until 27 December 2026, so there are no halves any more.",
    "bench_no_answers": "There is nothing to compare: either the trial has raised no point, or nobody has written the answers yet.",
    "bench_answers_broken": "The answers are invalid or incomplete, or they do not match this trial's judge file.",
    "bench_judge_held": "The current provider setting does not allow this bench judge. No wording attempt or sample was used.",
    "bench_not_here": "Nominate wording on the machine that runs the shared checks and has the Harness lead's desk. No sample was used here.",
    "bench_too_few": "A wording trial needs at least 90 eligible moments from three other projects. No attempt was recorded.",
    "bench_bad_wording": "Use --wording BEFORE AFTER without --old. Give two different, public single lines that fit the desk. The replacement must be no longer.",
    "bench_wrong_group": "Wording needs a group of labelled objections shared by at least two projects.",
    "bench_need_first": "First pass the same wording, part, scope and source projects on sample one and check its judge.",
    "bench_already_tried": "That wording was already tried. Discarded and submitted changes are not proposed again.",
    "bench_sample_taken": "Another trial used that second sample while this one ran. Try again on fresh moments.",
}
_EXAMPLES = """\
  harness bench collect                                  moments from what agents have recorded here
  harness bench label                                    what the person's next words mean, once for each moment
  harness bench try my_part.py:look --at end             a new part against saying nothing, first sample
  harness bench try my_part.py:look --old old.py:look --second --about hint
                                                         new against old, on the sample that is kept apart
  harness bench try my_part.py:look --about waits --wording 'Should I proceed?' 'What blocks me?'
                                                         compare one exact do sentence on other projects
  harness bench check-the-judge                          the last trial's points for a model of another company
  harness bench check-the-judge --answers FILE           how often the two agree
  harness bench wording ID                               proof behind the wording question on the lead's desk
  harness bench halves NAME --since 2026-12-27           threads with a part against threads without it

A part takes a recorded moment and returns {"points": [{"do": "..."}], "tokens": 0, "seconds": 0.0}.
An empty list means silence. The part never sees what the person wrote next.
Keep trials private because the judge receives proposed points and the owner's subsequent messages.
"""


def _between(one: tuple[float, float] | None, scale: float = 100, end: str = " %") -> str:
    return f"between {one[0] * scale:,.0f} and {one[1] * scale:,.0f}{end}" if one else "too few to say"


def _brackets(part: int, whole: int) -> str:
    from harness_core.bench import sure

    return f"({_between(sure.share(part, whole))})"


def _side(one: Any) -> str:
    if not one.points:
        said = "says nothing"
    else:
        said = (
            f"spoke in {one.spoke_a + one.spoke_c} of {one.moments} ({one.spoke_a} with an objection, {one.spoke_c} without), "
            f"came back to it {one.back} of {one.points} {_brackets(one.back, one.points)}, wrong {one.wrong}"
        )
    if one.worth is not None:
        said += f". As such moments really come: it speaks in {one.speaks:.0f} of 100, and {one.worth:.0f} of 100 points are worth it"
    return f"{said}, {one.tokens:,.0f} tokens and {one.seconds:.1f} s each"


def _gain(row: Any) -> str:
    if row.better is None:
        missing = "without" if row.objections else "with"
        return f"No moment {missing} an objection was tried here, so nobody knows what it does as they really come."
    return f"For 100 moments as they really come {row.better * 100:+,.0f}, {_between(row.between, end='')}."


def _tried(found: Any) -> tuple[dict[str, Any], str]:
    from harness_core.bench import trial

    said = [f"{found.id}, sample {found.sample}: {found.all.new.moments} moments, {found.all.objections} with an objection. Judge: {found.cost:,} tokens."]
    if found.all.objections < 0.4 * found.all.new.moments:
        said.append("There are no more with an objection, so the rest was filled up with others.")
    if found.failed:
        said.append(f"{found.failed} moments don't count, because one side or the judge gave no answer: {found.why}.")
    for row in (*found.rows, found.all):
        said += [
            f"\n{screen.name(row.project)}: {row.new.moments} moments, {row.objections} with an objection",
            f"  old: {_side(row.old)}",
            f"  new: {_side(row.new)}",
            f"  new against old: {row.verdict}. {_gain(row)} They differ in {row.differ} threads.",
        ]
    if len(found.kinds) > 1:
        said.append("\nNew, by kind of point")
        said += [f"  {screen.name(kind)}: came back to it {back} of {many} {_brackets(back, many)}, wrong {wrong}" for kind, many, back, wrong in found.kinds]
    keep, why = trial.rule(found)
    word = {True: "Better", False: "Not better", None: "Not proven"}[keep]
    new = found.all.new
    line = f"Bench: {word.lower()} on sample {found.sample}, {why}; it spoke in {new.spoke_a + new.spoke_c} of {new.moments}, the person came back to {new.back} of {new.points}, {new.wrong} wrong"
    said += [
        f"\n{word}: {why}.",
        "It counts once the second sample says the same (`--second`) and `harness bench check-the-judge` agrees in 8 of 10.",
        f"For the commit: {line}.",
    ]
    if found.id.startswith("wording."):
        next_step = "Then repeat the nomination with --second." if found.sample == 1 else "The periodic check can then ask the Harness lead."
        said[-2:] = [f"Run harness bench check-the-judge {found.id}. {next_step}" if keep else "Wording discarded. This pair will not be proposed again."]
    data = {"id": found.id, "keep": keep, "why": why, "line": line, "failed": found.failed, "kinds": found.kinds}
    sides = [{**row._asdict(), "old": row.old._asdict(), "new": row.new._asdict()} for row in (*found.rows, found.all)]
    return {**data, "rows": sides}, "\n".join(said)


def _collect(state: Path) -> tuple[dict[str, Any], str]:
    from harness_core.bench import collect, store

    found = collect.collect(state)
    with store.writing(state) as db:
        rows = db.execute("SELECT project, count(*), sum(ended), sum(kind = 'A'), sum(kind <> '') FROM moments GROUP BY 1 ORDER BY 2 DESC").fetchall()
    said = [f"{found.new.total()} new moments from {found.files} files, {found.size / 1e6:,.0f} MB in {found.seconds:.0f} s."]
    data = [
        {
            "project": project,
            "moments": many,
            "ended": ended,
            "labelled": labelled,
            "objections": bad,
            "new": found.new[project],
        }
        for project, many, ended, bad, labelled in rows
    ]
    said += [
        f"  {screen.name(str(x['project']))}: {x['moments']} moments, {x['new']} new, {x['ended']} at the real end of a turn, {_share(x['objections'], x['labelled'])}"
        for x in data
    ]
    return {"seconds": found.seconds, "bytes": found.size, "projects": data}, "\n".join(said)


def _share(part: int, whole: int) -> str:
    from harness_core.bench import sure

    if not whole:
        return "none has a label yet"
    return f"{part} of {whole} with an objection ({part / whole:.0%}, {_between(sure.share(part, whole))})"


def _label(state: Path) -> tuple[dict[str, Any], str]:
    from harness_core.bench import labels

    found = labels.label(state)
    many = found.done.total()
    said = [
        f"{many} moments sorted for {found.tokens:,} tokens, {found.tokens // max(1, many):,} each. {found.left} have no label yet{f': {found.why}' if found.why else ''}."
    ]
    projects = sorted({project for project, _ in found.done})
    said += [f"  {screen.name(p)}: {_share(found.done[p, 'A'], sum(found.done[p, k] for k in labels.KINDS))}" for p in projects]
    return {"done": many, "tokens": found.tokens, "left": found.left, "why": found.why}, "\n".join(said)


def _judge(state: Path, name: str, answers: Path | None) -> tuple[dict[str, Any], str]:
    from harness_core.bench import judge, sure

    if not answers:
        given = judge.give(state, name)
        order = f"Read {given.file} and do what stands at its beginning. Judge by yourself, and write only the file it names."
        said = (
            f"{given.many} cases lie in {given.file}\n"
            f"Give a child of another company this order (`harness consult` picks the model):\n  {order}\n"
            f"Then: harness bench check-the-judge --answers {given.answers}"
        )
        return {"file": str(given.file), "answers": str(given.answers), "many": given.many, "order": order}, said
    found = judge.compare(answers, state=state, name=name)
    many = found.many - found.missing
    good = found.good
    said = [f"The same in {found.same} of {many} ({_between(sure.share(found.same, many))})."]
    if found.missing:
        said.append(f"{found.missing} have no answer.")
    said += [f"  {n} times {first or 'nothing'} here and {other or 'nothing'} there" for (first, other), n in found.differ.most_common()]
    said.append("The judge can be trusted with this." if good else "Fewer than 8 of 10: the question for the judge is wrong, not the part.")
    return {"many": many, "same": found.same, "missing": found.missing, "good": good}, "\n".join(said)


def _halves(state: Path, name: str, since: float) -> tuple[dict[str, Any], str]:
    from harness_core.bench import compare

    if not since and name not in compare.FOR_ALL:
        raise HarnessError("bench_no_since")
    found = compare.halves_of(state, name, since)
    said, what = [f"Threads with {screen.name(name)} against those without it, since {words.told_at(since)}"], ""
    for one in found:
        if one.what != what:
            said.append(f"\n{(what := one.what).capitalize()}")
        with_, without = ("none" if x is None else f"{x:,.0f}" for x in (one.with_it, one.without))
        said.append(
            f"  {screen.name(one.project)}: {with_} with it ({one.cases[0]} from {one.threads[0]} threads), {without} without "
            f"({one.cases[1]} from {one.threads[1]}). Difference: {_between(one.more, 1, '')}, {one.verdict}"
        )
    return {"since": since, "halves": [one._asdict() for one in found]}, "\n".join(said)


def _when(text: str) -> float:
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        raise argparse.ArgumentTypeError("a day such as 2026-12-27, with an hour if you like") from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="harness bench",
        description="`harness bench`: a change of the harness is tried on work that really happened, in several projects, before any agent gets it.",
        epilog=_EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    json_too = argparse.ArgumentParser(add_help=False)
    json_too.add_argument("--json", action="store_true")
    what = parser.add_subparsers(dest="what", required=True)

    def command(name: str, does: str) -> argparse.ArgumentParser:
        return what.add_parser(name, help=does, parents=[json_too], allow_abbrev=False)

    command("collect", "moments from what was recorded here since the last time")
    command("label", "sort each new moment once")
    one = command("try", "run a part on moments, old against new")
    one.add_argument("part", metavar="PART", help="module:function or file.py:function")
    one.add_argument("--old", default="", metavar="PART", help="what it takes the place of. Without it: nothing is said")
    one.add_argument(
        "--wording",
        nargs=2,
        metavar=("BEFORE", "AFTER"),
        help="Nominate a public Harness sentence on the lead's machine. Replace only an exact do field from PART. "
        "Use --about with the largest objection group (waits, ignored, meant, unasked or way) shared by at least two projects. "
        "Check the judge on both samples. Only two wins go to the lead for a decision. No text is deployed.",
    )
    one.add_argument(
        "--at", choices=("end", "between", "both"), default="both", help="only where the turn had ended, or only where the agent was still at work"
    )
    one.add_argument("--second", action="store_true", help="the sample that is kept apart, without what any trial has seen of it before")
    one.add_argument(
        "--about",
        default="",
        metavar="WHAT",
        help="with --second: what the part is for, such as `hint`. What a trial about something else has seen may be used again",
    )
    one.add_argument("--from", dest="source", default="", metavar="PROJECT", help="the project the change comes from. It is left out")
    one.add_argument("--most", type=int, default=96, metavar="N", help="how many moments, 96 without it")
    one = command("check-the-judge", "let another company's model judge 40 again")
    one.add_argument("trial", nargs="?", default="", help="its ID, or `labels` for the sorting. Without it: the last trial")
    one.add_argument("--answers", type=Path, metavar="FILE", help="compare what came back")
    one = command("wording", "look up both sample results and judge checks on the Harness lead's machine")
    one.add_argument("reference", metavar="ID", help="reference from the desk")
    one = command("halves", "threads with a part against those without it")
    one.add_argument("name", metavar="NAME", help="the name under which the part divides the threads")
    one.add_argument("--since", type=_when, default=0.0, metavar="DAY", help="when it was switched on")
    return parser


def run(argv: Sequence[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    state = paths.resolve().state
    said: tuple[Mapping[str, Any], str]
    try:
        match args.what:
            case "collect":
                said = _collect(state)
            case "label":
                said = _label(state)
            case "try":
                from harness_core.bench import trial

                if args.most < 2:
                    parser.error("--most has to be 2 or more")
                pair = (args.wording[0], args.wording[1]) if args.wording else None
                found = trial.run(state, args.part, args.old, args.most, args.at, args.second, args.source, args.about, pair)
                said = _tried(found)
            case "check-the-judge":
                said = _judge(state, args.trial, args.answers)
            case "wording":
                from harness_core.bench import wording

                lines = wording.evidence(state, args.reference, time.time())
                said = {"lines": lines}, "\n".join(lines)
            case _:
                said = _halves(state, args.name, args.since)
    except HarnessError as exc:
        if exc.code not in _WHY:
            raise
        if exc.code == "bench_wrong_group" and (topic := exc.detail.get("topic")):
            print(f"The largest eligible group is --about {topic}. No sample was used.", file=sys.stderr)
        else:
            print(_WHY[exc.code], file=sys.stderr)
        return 1
    print(json.dumps(screen.data(said[0])) if args.json else said[1])
    return 0
