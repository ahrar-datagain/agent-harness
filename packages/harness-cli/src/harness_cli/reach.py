"""`harness reach`: the places most like those that your work has changed. The rule may have to hold there as well.
With `--users`: everything that uses what was changed."""

import argparse
import json
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    calm_git,
    language_server,
    needs,
    own_changes,
    parity,
    radar,
    reach,
    screen,
    seams,
    users,
    ways_found,
)
from harness_core.errors import HarnessError

_LITTLE_USE = (
    f"The list would be of little use: more than {reach.MANY} places are hardly one piece of work, and what is like all of them says "
    "little. Name the commits of one piece instead: harness reach BASE..TIP"
)

_READ: Final = needs.HAS["code that is read"][0]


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


def _text(found: reach.Reach, top: int | None, loose: int, ways: Sequence[str]) -> str:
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
    if ways:
        said.append("They lie on " + "\nand on ".join(ways))
    if found.new:
        new = ", ".join(
            f"{screen.name(name)} ({n})" for name, n in found.new[: reach.ASKED]
        )
        said.append(f"Newly called in several of them, perhaps your rule: {new}")
    if not found.changed:
        said.append(f"No place in {_READ} was changed, and only those are read here.")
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


def beside(state: Path, mine: object, unit: str, line: Mapping[str, str], now: float) -> tuple[dict[str, Any], list[str]]:  # fmt: skip
    """Whoever says "ready" sees the first places in which their rule may have been forgotten. More than `MANY` are no piece."""
    if not line["tip"]:
        return {}, []
    try:
        repo = _repository(Path.cwd())
        begin = own_changes.since(repo, line["branch"], line["tip"])
        found = reach.look(repo, begin.commit, line["tip"]) if begin else None
    except (HarnessError, OSError, ValueError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        why = [] if code == "reach_nothing_above" else [f"Whether a place was forgotten can't be said here ({code})."]  # fmt: skip
        return {"reach": {"why": code}}, why
    if not found or not found.found or len(found.changed) > reach.MANY:
        return {}, []
    first = [_line(n, one) for n, one in enumerate(found.found[:3], 1)]
    return {"reach": {"places": first}}, ["These places are most like what you have changed. If your rule has to hold there too, repair them and say \"ready\" once more:", *first]  # fmt: skip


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


def _user(one: users.User) -> str:
    at = ",".join(map(str, one.lines[:4])) + ("…" if len(one.lines) > 4 else "")
    said = f"    {screen.name(one.path)}:{at}  {one.name if one.name == users.TOP else screen.name(one.name)}"
    notes = [one.how] if one.how else []
    notes += ["changed as well"] if one.changed else []
    notes += [screen.line(some) for some in one.addresses]
    return said + (f"  ({'; '.join(notes)})" if notes else "")


def _part(one: users.Part, top: int, unsure: int) -> list[str]:
    where = screen.name(one.path) + (f":{one.line}" if one.line else "")
    gone = one.state in (users.GONE, users.MOVED)
    state = "" if one.state == users.CHANGED else f"  ({one.state})"
    said = [f"\n{where}  {screen.name(one.name)}{state}"]
    said += [f"  Address: {screen.line(some)}" for some in one.addresses]
    sure = [some for some in one.users if some.sure]
    others = one.users[len(sure) :]
    if sure:
        does = ("still names" if gone else "uses") if len(sure) == 1 else ("still name" if gone else "use")  # fmt: skip
        said.append(f"  {_many(len(sure), 'place')} {does} it:")
        said += map(_user, sure[:top])
        if len(sure) > top:
            said.append(f"    and {len(sure) - top:,} more. --top N shows more.")
    if others:
        stand = "place has" if len(others) == 1 else "places have"
        said.append(f"  Not certain, {len(others):,} {stand} the name behind something of which nobody knows what it is:")  # fmt: skip
        said += map(_user, others[:unsure])
        if len(others) > unsure:
            said.append(f"    and {len(others) - unsure:,} more. --top N shows more.")
    if one.unasked:
        said.append(f"  The name stands at {one.unasked:,} other places behind a dot. That is too many to ask what it means there, so one of them can be a use.")  # fmt: skip
    return said


def _grep(found: users.Users) -> str:
    asked = "git grep -nE {} -- '*.ts' '*.tsx' '*.js' '*.jsx' '*.vue' '*.svelte'"
    return screen.command(asked, found.pattern) if found.pattern else ""


def _users_text(found: users.Users, top: int | None, loose: int) -> str:
    files = len({one.path for one in found.parts})
    said = [f"{_many(found.commits, 'commit')} since {found.base[:10]}: {_many(len(found.parts), 'thing')} changed in {_many(files, 'file')}. Looked for in {_many(found.files, 'file')}."]  # fmt: skip
    if loose:
        said.append(f"{_many(loose, 'open file')} with changes that are in no commit yet. They don't count here.")  # fmt: skip
    if not found.parts:
        return "\n".join([*said, f"Nothing in {_READ} was changed, and only those are read here."])  # fmt: skip
    if found.not_looked:
        said.append(found.not_looked)
    if len(found.parts) > reach.MANY and top is None:
        said.append(f"\nMore than {reach.MANY} are hardly one repair. Name its commits: harness reach --users BASE..TIP. --top {users.SHOWN} shows it all the same.")  # fmt: skip
        return "\n".join(said)
    for one in found.parts:
        if one.users or one.addresses or one.unasked:
            said += _part(one, top or users.SHOWN, top or users.UNSURE)
    rest = [one for one in found.parts if not one.users and not one.addresses and not one.unasked]  # fmt: skip
    if unseen := [one for one in rest if not one.looked]:
        names = ", ".join(f"{screen.name(one.name)} ({screen.name(one.path)})" for one in unseen)  # fmt: skip
        said.append(f"\nNobody looked for the users of these: {names}.")
    if alone := [one for one in rest if one.looked]:
        names = [f"{screen.name(one.name)} ({screen.name(one.path)}{'' if one.state == users.CHANGED else ', ' + one.state.partition(',')[0]})" for one in alone]  # fmt: skip
        said.append("\nNobody uses these by their name: " + ", ".join(names) + ".")
    if found.no_longer:
        said.append("\nAddresses that are no longer there: " + ", ".join(map(screen.line, found.no_longer)))  # fmt: skip
    if found.pattern:
        command = _grep(found) or "(an address has a sign in it that no command takes safely, so look by hand)"  # fmt: skip
        said.append(f"\nThe screens ask an address from another repository. This finds them there:\n  {command}")  # fmt: skip
    said.append("\nIt runs nothing. It doesn't see:")
    said += [f"- {what}" for what in users.UNSEEN]
    return "\n".join(said)


def _users_data(found: users.Users, top: int, unsure: int, loose: int) -> dict[str, Any]:  # fmt: skip
    def user(one: users.User) -> dict[str, Any]:
        said = one._asdict() | {"path": _exact(one.path), "name": _exact(one.name)}
        return said | {"addresses": [_exact(some) for some in one.addresses]}

    def part(one: users.Part) -> dict[str, Any]:
        sure = [some for some in one.users if some.sure]
        others = one.users[len(sure) :]
        return {
            **{"path": _exact(one.path), "name": _exact(one.name), "line": one.line},
            **{
                "state": one.state,
                "addresses": [_exact(some) for some in one.addresses],
            },
            "users": [user(some) for some in (*sure[:top], *others[:unsure])],
            "more": {
                "sure": max(len(sure) - top, 0),
                "not_sure": max(len(others) - unsure, 0),
            },  # fmt: skip
            "not_asked": one.unasked,
            "looked": one.looked,
        }

    return {
        **{"base": found.base, "tip": found.tip, "commits": found.commits},
        **{"open_files": loose, "files": found.files},
        "changed": [part(one) for one in found.parts],
        "no_longer_there": [_exact(one) for one in found.no_longer],
        "grep": _grep(found),
        "not_looked": found.not_looked,
        "unseen": list(users.UNSEEN),
    }


def _lists(files: Sequence[Path]) -> list[str]:
    found: list[str] = []
    for path in files:
        try:
            found.append(path.read_text())
        except (OSError, UnicodeDecodeError) as exc:
            why = exc.strerror if isinstance(exc, OSError) else "it is no text"
            raise ValueError(f"{screen.name(path)} can't be read: {why}") from None
    return found


def _seams_data(found: seams.Seams) -> dict[str, Any]:
    def exact(value: Any) -> Any:
        if isinstance(value, str):
            return _exact(value)
        if isinstance(value, (list, tuple)):
            return [exact(one) for one in cast(Sequence[Any], value)]
        return value

    def row(one: seams.Shared | seams.Use | seams.Part) -> dict[str, Any]:
        return {key: exact(value) for key, value in one._asdict().items()}

    return {
        "start": found.start,
        "end": found.end,
        "start_is_in_end": not found.apart,
        "needed": found.needed,
        "why": found.why,
        "pieces": [row(one) for one in found.parts],
        "in_no_list": found.loose,
        "solved_in_a_merge": {c: exact(paths) for c, paths in found.solved.items()},
        "begun_with_unknown": exact(found.unknown),
        "pairs": [
            {
                "a": exact(one.a.name),
                "b": exact(one.b.name),
                "a_commits": one.a.commits,
                "b_commits": one.b.commits,
                "files": [row(some) for some in one.files],
                "uses": [row(some) for some in one.uses],
                "near": exact(one.near),
                "names": exact(one.names),
            }
            for one in found.pairs
        ],
        "order": seams.text(found) if found.needed else "",
    }


def _seams(repo: Path, start: str, end: str, files: Sequence[Path], data: bool) -> int:
    """The order for whoever reads where the pieces of a version meet. It starts nobody."""
    try:
        found = seams.look(repo, start, end, _lists(files))
    except HarnessError as exc:
        if exc.code not in seams.HINTS:
            raise
        print(seams.HINTS[exc.code].format_map(exc.detail), file=sys.stderr)
        return 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    if data:
        print(json.dumps(screen.data(_seams_data(found))))
    elif found.needed:
        print(seams.text(found), end="")
    else:
        print(f"Nothing to read: {found.why}")
    return 0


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
        help=f"how many are shown, {reach.SHOWN} without it. With --users that many for each thing that was changed",
    )
    parser.add_argument(
        "--pieces",
        type=Path,
        action="append",
        metavar="FILE",
        help="print the order for a reader of the places where the pieces of a version meet. BASE is the last version whose seams "
        "were read, TIP the version, and the file says which commits belong to which piece. Once for each version in between",
    )
    parser.add_argument(
        "--users",
        action="store_true",
        help="who uses what was changed: every place that calls or names it, for whoever reads a repair",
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
        if args.pieces:
            if args.top is not None or args.users:
                parser.error("--top and --users are not for --pieces")
            if not base or not tip:
                parser.error(
                    "--pieces needs both: the last version whose seams were read, and this one, as in BASE..TIP"
                )
            return _seams(repo, base, tip, args.pieces, args.json)
        if not needs.fits("harness reach", repo):
            # Nothing has failed, but whoever wants data gets none.
            print(needs.lacks("harness reach", repo), file=sys.stderr if args.json else sys.stdout)  # fmt: skip
            return int(args.json)
        tip = tip or "HEAD"
        base = base or _start(repo)
        for number in (signal.SIGTERM, signal.SIGHUP) if args.users else ():
            # A time limit ends it as Ctrl-C does, so that its folder and its server go with it.
            signal.signal(number, lambda n, _: sys.exit(128 + n))
        # More of them than that are hardly one repair, and nobody waits for a list that isn't shown.
        most = 0 if args.top else reach.MANY
        found = users.look(repo, base, tip, most) if args.users else reach.look(repo, base, tip)  # fmt: skip
        # A branch without a commit has none.
        asked_head = ("rev-parse", "--verify", "--quiet", "HEAD")
        head = calm_git.look(repo, *asked_head, missing=True).decode().strip()
        loose = _open_files(repo) if found.tip == head else 0
    except HarnessError as exc:
        hints = {**reach.HINTS, **language_server.HINTS}
        if exc.code not in hints:
            raise
        print(hints[exc.code].format_map(exc.detail), file=sys.stderr)
        return 1
    top: int | None = args.top
    if isinstance(found, users.Users):
        data = _users_data(found, top or users.SHOWN, top or users.UNSURE, loose)
        text = _users_text(found, top, loose)
    else:
        # More places than that are no piece of work, and lie on nearly every way.
        places = [f"{one.path}:{one.name}" for one in found.changed]
        ways = [one.said for one in ways_found.lie_on(repo, places)] if len(places) <= reach.MANY else []  # fmt: skip
        data = {**_data(found, top or reach.SHOWN, loose), "ways": ways}
        text = _text(found, top, loose, ways)
    # Plain letters only: a terminal would act on some of the signs that JSON leaves as they are.
    print(json.dumps(screen.data(data)) if args.json else text)
    return 0
