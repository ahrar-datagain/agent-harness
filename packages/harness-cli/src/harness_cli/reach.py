"""`harness reach`: the places most like those that your work has changed. The rule may have to hold there as well."""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from harness_core import calm_git, parity, radar, reach, screen
from harness_core.errors import HarnessError

_LITTLE_USE = (
    f"The list would be of little use: more than {reach.MANY} places are hardly one piece of work, and what is like all of them says "
    "little. Name the commits of one piece instead: harness reach BASE..TIP"
)


def _repository(folder: Path) -> Path:
    try:
        raw = calm_git.look(folder, "rev-parse", "--show-toplevel")
    except HarnessError:
        raise HarnessError("reach_no_repository") from None
    return Path(os.fsdecode(raw).rstrip("\n"))


def _start(repo: Path) -> str:
    """Where the branch left the published line."""
    try:
        base, _ = parity.deletion_base(radar.canonical_workspace(repo), repo)
    except HarnessError:
        # It also asks for rules that only matter to whoever lands or deletes.
        base = None
    if not base or base == "HEAD":
        raise HarnessError("reach_no_start")
    return base


def _open_files(repo: Path) -> int:
    """How many program files have changes that are in no commit yet, new ones too."""
    raw = calm_git.look(repo, "diff", "--name-only", "-z", "HEAD")
    raw += calm_git.look(repo, "ls-files", "--others", "--exclude-standard", "-z")
    return sum(reach.is_code(os.fsdecode(name)) for name in raw.split(b"\0"))


def _many(count: int, one: str) -> str:
    return f"{count:,} {one}{'' if count == 1 else 's'}"


def _line(n: int, one: reach.Found) -> str:
    where = screen.name(f"{one.path}:{one.line}")
    return f"{n:3}. {where}  {screen.name(one.name)}\n     {reach.why(one)}".rstrip()


def _text(found: reach.Reach, top: int | None, loose: int) -> str:
    files = len({one.path for one in found.changed})
    first = f"{_many(found.commits, 'commit')} since {found.base[:10]}: {_many(len(found.changed), 'place')} changed"
    if found.changed:
        others = _many(found.places - len(found.changed), "other")
        first += f" in {_many(files, 'file')}, compared with {others} in {_many(found.files, 'file')}"
    said = [first + "."]
    if loose:
        said.append(
            f"{_many(loose, 'open file')} with changes that are in no commit yet. They don't count here."
        )
    if found.new:
        new = ", ".join(
            f"{screen.name(name)} ({n})" for name, n in found.new[: reach.ASKED]
        )
        said.append(f"Newly called in several of them, perhaps your rule: {new}")
    if not found.changed:
        said.append(
            "No place in a program was changed, so there is nothing to compare."
        )
        return "\n".join(said)
    if len(found.changed) > reach.MANY:
        said.append(f"\n{_LITTLE_USE}")
        if top is None:
            said.append(f"--top {reach.SHOWN} shows it all the same.")
            return "\n".join(said)
    shown = found.found[: top or reach.SHOWN]
    if not shown:
        said.append("No other place has anything rare in common with them.")
    else:
        said.append(
            f"\nYou haven't changed these {len(shown)}, and they are most like what you have changed. Does your rule have to hold there too?"
            if len(shown) > 1
            else "\nYou haven't changed this one, and it is most like what you have changed. Does your rule have to hold there too?"
        )
        said += [_line(n, one) for n, one in enumerate(shown, 1)]
        if more := len(found.found) - len(shown):
            said.append(
                f"\n{_many(more, 'more place')} with something rare in common. --top N shows more."
            )
    said.append(
        "\nThis is a search for likeness and proves nothing. In more than half of the measured pieces it had none of the places "
        "that were forgotten. It doesn't see:"
    )
    said += [f"- {what}" for what in reach.UNSEEN]
    return "\n".join(said)


def _exact(text: str) -> str:
    """For a program as it is, but nothing that a line for people would hide."""
    return screen.HIDDEN if screen.name(text) == screen.HIDDEN else text


def _data(found: reach.Reach, top: int, loose: int) -> dict[str, Any]:
    def row(one: reach.Place | reach.Found) -> dict[str, Any]:
        return {"path": _exact(one.path), "name": _exact(one.name), "line": one.line}

    return {
        "base": found.base,
        "tip": found.tip,
        "commits": found.commits,
        "open_files": loose,
        "changed": [row(one) for one in found.changed],
        "of_little_use": len(found.changed) > reach.MANY,
        "compared_with": found.places - len(found.changed),
        "new": [{"name": _exact(name), "places": n} for name, n in found.new],
        "places": [
            row(one)
            | {
                "like": _exact(one.like),
                "like_path": _exact(one.like_path),
                "shares": [_exact(name) for name in one.shares],
            }
            for one in found.found[:top]
        ],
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
        "--top",
        type=int,
        metavar="N",
        help=f"how many are shown, {reach.SHOWN} without it",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.top is not None and args.top < 1:
        parser.error("--top has to be 1 or more")
    try:
        repo = _repository(args.repo)
        base, dots, tip = args.range.partition("..")
        if dots and tip.startswith("."):
            parser.error("two dots, as in BASE..TIP")
        tip = tip or "HEAD"
        found = reach.look(repo, base or _start(repo), tip)
        # A branch without a commit has none.
        asked_head = ("rev-parse", "--verify", "--quiet", "HEAD")
        head = calm_git.look(repo, *asked_head, missing=True).decode().strip()
        loose = _open_files(repo) if found.tip == head else 0
    except HarnessError as exc:
        if exc.code not in reach.HINTS:
            raise
        print(reach.HINTS[exc.code], file=sys.stderr)
        return 1
    if args.json:
        said = screen.data(_data(found, args.top or reach.SHOWN, loose))
        # Plain letters only: a terminal would act on some of the signs that JSON leaves as they are.
        print(json.dumps(said))
    else:
        print(_text(found, args.top, loose))
    return 0
