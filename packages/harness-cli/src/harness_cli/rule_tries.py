"""A rule for code out of a repair: the question at the hand-in, and the try that decides."""

import argparse
import os
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from harness_core import (
    calm_git,
    code_rules,
    neighbours,
    older,
    older_git,
    own_changes,
    parity,
    rule_proof,
    threads,
    who_has,
    words,
)
from harness_core.errors import HarnessError

type Said = tuple[dict[str, Any], list[str]]
FAILS: Final = (rule_proof.Refused, code_rules.BrokenRule, subprocess.TimeoutExpired)
_SHOWN: Final = 60
_LOOK: Final = (
    "Look at each: on which day does it really go wrong? It is no mistake if something around it already sets the limit, if a key"
    " forbids it, or if the result stays the same."
)


def arguments(one: argparse.ArgumentParser) -> None:
    one.add_argument("file", type=Path, help="The rule, written for ast-grep (docs/code-rules.md).")  # fmt: skip
    one.add_argument("--repair", default="HEAD", metavar="COMMIT or ID", help="The commit that repairs the mistake, or the number of the fault. Without it your last commit.")  # fmt: skip
    one.add_argument("--looked", type=int, metavar="N", help="You have looked at all N hits in today's code. With it the rule is taken.")  # fmt: skip
    one.add_argument("--wrong", nargs="+", default=[], metavar="PATH:LINE", help="Which of them are no mistake.")  # fmt: skip


def answer(args: argparse.Namespace, faults: Sequence[older.Open], past: Sequence[older.Past]) -> Said:  # fmt: skip
    raw = calm_git.look(Path.cwd(), "rev-parse", "--show-toplevel")
    repo = Path(os.fsdecode(raw).rstrip("\n"))
    known = {number: one.of if one.how == older.LIVE else "" for one in past for number in one.numbers}  # fmt: skip
    known |= {number: one.commit for one in faults for number in one.numbers}
    if not (its := known.get(args.repair, args.repair)):
        raise rule_proof.Refused(f"Nobody has named the repair of {args.repair} yet. Say its commit instead.")  # fmt: skip
    [commit] = who_has.commits_of(repo, [its])
    if not commit:
        raise rule_proof.Refused(f"This repository has no commit {its}.")  # fmt: skip
    message = parity.read(repo, "show", "-s", "--format=%B", commit, "--")
    numbers = {args.repair, *older_git.mended(message.decode(errors="replace"))}
    places = {(one.path, one.place) for one in faults if one.path and not numbers.isdisjoint(one.numbers)}  # fmt: skip
    proof = rule_proof.judge(repo, args.file, commit, [path for path, _ in places])
    many = len(proof.today)
    rows = [f"{proof.id} is red before {proof.repair[:12]} and silent after it:", *(f"  {at}" for at in proof.caught)]  # fmt: skip
    if args.looked is None:
        named_ = ", ".join(f"{path} {function}".strip() for path, function in sorted(places))  # fmt: skip
        rows += [f"Is that the mistake? {f'The register names {named_}.' if places else 'Nobody has written down where it was.'}"]  # fmt: skip
        rows += [f"In today's code it is red at {many} place{'s' * (many != 1)}:" if many else "In today's code it is red nowhere."]  # fmt: skip
        rows += [f"  {at}  {text}" for at, text in [*proof.today.items()][:_SHOWN]]
        rows += [f"  and {many - _SHOWN} more, all with --json"] * (many > _SHOWN)
        rows += [_LOOK] * bool(many)
        rows += [f"The same call with `--looked {many}` takes the rule{', and `--wrong PATH:LINE ...` names those that are no mistake' * bool(many)}."]  # fmt: skip
        return proof._asdict(), rows
    day = words.told_at(time.time(), "%-d %b %Y")
    to = rule_proof.take(repo, args.file, proof, args.looked, args.wrong, day)
    rows = [f"{to.relative_to(repo)} is there, and every check uses it from now on. Commit it with your repair."]  # fmt: skip
    return {**proof._asdict(), "file": str(to)}, rows


def asks(state: Path, mine: object, unit: str, line: Mapping[str, str], now: float) -> Said:  # fmt: skip
    """Whoever hands in a repair is asked once whether a program could have seen the mistake."""
    if not line["tip"]:
        return {}, []
    try:
        repo = Path.cwd()
        begin = own_changes.since(repo, line["branch"], line["tip"])
        if not begin:
            return {}, []
        span = [line["tip"], *([f"^{begin.commit}"] if begin.commit else [])]
        raw = parity.read(repo, "log", "--grep=^Mends:", "--format=%B", *span, "--")
        ids = older.first_time(state, now, older_git.mended(raw.decode(errors="replace")))  # fmt: skip
    except (HarnessError, OSError, ValueError, *neighbours.broken()) as exc:
        return {"rule": {"why": type(exc).__name__}}, []
    if not ids:
        return {}, []
    names = threads.one_line(", ".join(ids[:3]) + (f" and {len(ids) - 3} more" if len(ids) > 3 else ""), 80)  # fmt: skip
    return {"rule": {"mended": ids}}, [f"Could a program have seen {names} before a reader did? Then try a rule on your repair with `harness older rule RULE.yml`. No answer is fine."]  # fmt: skip
