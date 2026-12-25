"""`harness reach`: the places most like those that your work has changed. The rule may have to hold there as well."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from harness_core import calm_git, parity, radar, reach, screen
from harness_core.errors import HarnessError

_HINTS = {
    "reach_commit_unknown": "Git does not know one of these commits here. Fetch it first, or name another one.",
    "reach_no_common_commit": "These two have no commit in common, so nobody can say what was changed.",
    "reach_no_start": "Nobody knows here where this work began. Say it: harness reach BASE..HEAD",
}


def _start(repo: Path) -> str:
    """Where the branch left the published line."""
    base, _ = parity.deletion_base(radar.canonical_workspace(repo), repo)
    if not base or base == "HEAD":
        raise HarnessError("reach_no_start")
    return base


def _open_files(repo: Path) -> int:
    """How many program files have changes that are in no commit yet."""
    raw = calm_git.look(repo, "diff", "--name-only", "-z", "HEAD")
    return sum(reach.is_code(name) for name in raw.decode(errors="replace").split("\0"))


def _many(count: int, one: str) -> str:
    return f"{count:,} {one}{'' if count == 1 else 's'}"


def _line(n: int, one: reach.Found) -> str:
    where = screen.name(f"{one.path}:{one.line}")
    said = f"{n:3}. {where}  {screen.name(one.name)}\n     "
    if one.like:
        said += f"like {screen.name(one.like)}"
        if one.shares:
            said += ", both have " + ", ".join(map(screen.name, one.shares))
        said += "."
    if one.lacks:
        said += " Doesn't have " + ", ".join(map(screen.name, one.lacks)) + "."
    return said.rstrip()


def _text(found: reach.Reach, top: int, loose: int) -> str:
    files = len({one.path for one in found.changed})
    said = [
        f"{_many(found.commits, 'commit')} since {found.base[:10]}: {_many(len(found.changed), 'place')} changed in "
        f"{_many(files, 'file')}, compared with {_many(found.places - len(found.changed), 'other')} in {_many(found.files, 'file')}."
    ]
    if loose:
        said.append(
            f"{_many(loose, 'open file')} with changes that are in no commit yet. They don't count here."
        )
    if found.new:
        new = ", ".join(f"{screen.name(name)} ({n})" for name, n in found.new[:3])
        said.append(f"New in several of them, probably your rule: {new}")
    if not found.changed:
        said.append(
            "No place in a program was changed, so there is nothing to compare."
        )
        return "\n".join(said)
    first = found.found[:top]
    if not first:
        said.append("No other place has anything rare in common with them.")
    else:
        if len(found.changed) > reach.MANY:
            said.append(
                f"\nThis list is of little use: more than {reach.MANY} places are hardly one piece of work, and of 7 such ones it "
                "helped in 2. Don't work through it. Name the commits of one piece instead: harness reach BASE..TIP"
            )
        said.append(
            f"\nYou haven't changed these {len(first)}, and they are most like what you have changed. Does your rule have to hold there too?"
            if len(first) > 1
            else "\nYou haven't changed this one, and it is most like what you have changed. Does your rule have to hold there too?"
        )
        said += [_line(n, one) for n, one in enumerate(first, 1)]
        if more := len(found.found) - len(first):
            said.append(
                f"\n{_many(more, 'more place')} with something rare in common. --top N shows more."
            )
    said.append("\nThis is a search for likeness and proves nothing. It doesn't see:")
    said += [f"- {what}" for what in reach.UNSEEN]
    return "\n".join(said)


def _data(found: reach.Reach, top: int, loose: int) -> dict[str, Any]:
    return {
        "base": found.base,
        "tip": found.tip,
        "commits": found.commits,
        "open_files": loose,
        "changed": [
            {"path": one.path, "name": one.name, "line": one.line}
            for one in found.changed
        ],
        "of_little_use": len(found.changed) > reach.MANY,
        "compared_with": found.places - len(found.changed),
        "new": [{"name": name, "places": n} for name, n in found.new],
        "places": [one._asdict() for one in found.found[:top]],
        "more": max(len(found.found) - top, 0),
        "unseen": list(reach.UNSEEN),
    }


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="harness reach", description=__doc__, allow_abbrev=False
    )
    parser.add_argument(
        "range",
        nargs="?",
        default="",
        metavar="BASE..TIP",
        help="the commits of your work. Without it: from where this branch left the published line to HEAD",
    )
    parser.add_argument(
        "--repo", type=Path, default=Path(), metavar="FOLDER", help="another checkout"
    )
    parser.add_argument(
        "--top", type=int, default=reach.SHOWN, metavar="N", help="how many are shown"
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.top < 1:
        parser.error("--top has to be 1 or more")
    try:
        asked = ("rev-parse", "--show-toplevel")
        repo = Path(calm_git.look(args.repo, *asked).decode().rstrip("\n"))
        base, dots, tip = args.range.partition("..")
        if dots and tip.startswith("."):
            parser.error("two dots, as in BASE..TIP")
        tip = tip or "HEAD"
        found = reach.look(repo, base or _start(repo), tip)
        loose = _open_files(repo) if tip == "HEAD" else 0
    except HarnessError as exc:
        if exc.code not in _HINTS:
            raise
        print(_HINTS[exc.code], file=sys.stderr)
        return 1
    if args.json:
        said = screen.data(_data(found, args.top, loose))
        print(json.dumps(said, ensure_ascii=False))
    else:
        print(_text(found, args.top, loose))
    return 0
