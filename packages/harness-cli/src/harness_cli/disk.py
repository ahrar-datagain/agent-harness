"""Show who has taken the disk of this machine, and when it will be full."""

import argparse
import json
import re
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, cast

from harness_core import (
    disk,
    disk_clean,
    disk_cleaners,
    disk_look,
    disk_night,
    disk_shm,
    paths,
)
from harness_core.errors import HarnessError, render

_HINTS = {
    "disk_settings_invalid": "In disk.toml, [owners] "
    'says whose a folder is, for example "~/archive" = "Old papers". Nothing else belongs into this file. See docs/disk.md.',
    "disk_clean_unknown_use": "Nothing goes, because this machine can't say which folders are in use. That needs Linux.",
    "disk_docker_silent": "Nothing goes, because Docker doesn't answer, and its containers may have some of the folders.",
    "disk_keep_unreadable": "Nothing goes, because nobody can read this line of ~/.config/janitor/keep. It has to be like "
    "`path /tmp/x 2027-01-31 who why`.",
    "disk_look_at_work": "Somebody looks at this disk already. `harness disk` shows it when it is done.",
    "disk_not_installed": "The timer calls the installed harness, so set it up with it: ~/.local/bin/harness disk hourly --apply",
    "disk_unit_foreign": "A file with the name of our timer or its service was not written by this command. Look at it first.",
    "disk_timer_on": "The timer could not be switched off, or nobody could say whether it is. Its files are still there. "
    "Look at it: systemctl --user status harness-disk.timer",
    "disk_run_at_work": "The timer is off, and its files are still there, because a run is at work. Wait for its end, then remove again.",
    "disk_size_invalid": "Write a size as 1536, 300MB or 1.5GB.",
    "disk_cleaner_invalid": "Name the cleaner in small letters, digits, dots and dashes, and say with --every how often it runs.",
    "disk_cleaner_too_many": "So many cleaners are not kept. Is the name another one each time? `--gone` forgets one.",
    "no_scheduler": "The hourly run needs systemd for this user, and it did not answer. With another scheduler call "
    "`harness disk hourly --now` once an hour.",
}
_LEAST = disk.GB // 10


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="harness disk",
        description="Who has taken the disk of this machine, how much came in a week, and when it will be full. It only "
        "reads. Without a command it shows the last look, which takes no time.",
        allow_abbrev=False,
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--owner",
        metavar="TEXT",
        help="the largest folders of every owner whose name has this in it",
    )
    of = parser.add_subparsers(
        dest="command", metavar="look | clean | hourly | cleaned"
    )
    look = of.add_parser(
        "look",
        help="look at the whole disk now. It takes minutes on a full machine, and hardly anything else notices it",
        allow_abbrev=False,
    )
    look.add_argument(
        "--minutes",
        type=float,
        default=disk_look.LIMIT_S / 60,
        help="end after this time and say what is missing (default: %(default)g)",
    )
    clean = of.add_parser(
        "clean",
        help="show which leftovers of tests, builds and agents in the temporary folder nobody needs any more",
        description="It looks only at folders that pytest, Go and Claude name in their own way. One stays if anybody has "
        "touched it lately, or if a program, a container, an open conversation or the keep file has it.",
        allow_abbrev=False,
    )
    clean.add_argument("--apply", action="store_true", help="remove them")
    hourly = of.add_parser(
        "hourly",
        help="show the timer that keeps the free space and clears leftovers every hour, and looks once a night",
        allow_abbrev=False,
    )
    one = hourly.add_mutually_exclusive_group()
    one.add_argument("--apply", action="store_true", help="write it and switch it on")
    one.add_argument("--remove", action="store_true", help="switch it off, remove it")
    one.add_argument("--now", action="store_true", help="what the timer calls")
    cleaned = of.add_parser(
        "cleaned",
        help="for programs that clean up: say after each run what was removed, what was left and why",
        description="Any program that clears something away calls this once at the end of each run. If it says nothing any more, "
        "refuses for days, or leaves for days what it could remove, somebody hears of it at the start of a session.",
        allow_abbrev=False,
    )
    cleaned.add_argument("name")
    cleaned.add_argument(
        "--every", type=_time, metavar="TIME", help="how often it runs: 15m, 6h, 1d"
    )
    cleaned.add_argument("--removed", type=str, default="0", metavar="SIZE")
    cleaned.add_argument(
        "--could",
        type=str,
        default="0",
        metavar="SIZE",
        help="what it has left, though its rules would let it go",
    )
    cleaned.add_argument(
        "--refused", default="", metavar="WHY", help="why it must not work now"
    )
    cleaned.add_argument(
        "--gone",
        action="store_true",
        help="this program is no more, so nobody misses it",
    )
    return parser


def _time(text: str) -> float:
    match = re.fullmatch(r"(\d{1,4})(m|h|d)", text)
    if not match or not int(match[1]):
        raise argparse.ArgumentTypeError("write a time as 15m, 6h or 1d")
    return int(match[1]) * {"m": 60, "h": 3600, "d": 86_400}[match[2]]


def run(argv: Sequence[str]) -> int:
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except HarnessError as exc:
        print(render(exc), file=sys.stderr)
        if hint := _HINTS.get(exc.code):
            print(hint, file=sys.stderr)
        return 1


def _run(args: argparse.Namespace) -> int:
    config = paths.resolve()
    if args.command == "hourly":
        return _hourly(args, config)
    if args.command == "clean":
        return _clean(args, config)
    if args.command == "cleaned":
        return _cleaned(args, config)
    # A wrong setting is said now, and not by a look in the middle of the night.
    disk_look.settings(config)
    if args.command == "look":
        disk_look.look(config, limit_s=max(0.0, args.minutes * 60))
    now = time.time()
    said, last = disk.read(config), disk_look.last(config)
    size, _, free = disk.space(config)
    floor = disk.floor(config, size)
    date = disk.judge(cast(list[disk.Reading], said["free"]), size, free, floor, now)
    days, of = disk.grown(said["looks"])
    if args.json:
        about = {**date._asdict(), "size": size, "free": free}
        about |= {"days": None if date.days == float("inf") else date.days}
        print(
            json.dumps(
                {
                    "schema": 1,
                    "date": about,
                    "look": dict(last),
                    "grown": {"days": days, "owners": of},
                    "cleaners": disk_cleaners.read(config),
                }
            )
        )
        return 0
    begins = {"now": "Somebody has to act now: ", "soon": "Soon: "}.get(date.level, "")
    print(f"{begins}{disk.words(date, size, free, disk.needs(config))}")
    for also in disk.others(config).values():
        print(also)
    for text in disk_cleaners.trouble(config, now):
        print(f"A clean-up needs somebody: {text}.")
    if not last:
        print("Nobody has looked at this disk yet: harness disk look")
        _cleaners(config, now)
        return 0
    _show(config, last, days, of, now, args.owner)
    return 0


def _show(
    config: paths.HarnessPaths,
    last: Mapping[str, Any],
    days: float,
    of: Mapping[str, int],
    now: float,
    owner: str | None,
) -> None:
    home = str(config.home)
    age = (now - last["at"]) / disk.HOUR
    old = f", {age / 24:.0f} days ago" if age >= 48 else ""
    print(
        f"Looked at {datetime.fromtimestamp(last['at']):%-d %b %H:%M}{old}: "
        f"{last['files']:,} files in {last['took']:.0f} s"
    )
    rows = [row for row in last["owners"] if row["size"] >= _LEAST]
    if owner is not None:
        some = [row for row in rows if owner.casefold() in row["owner"].casefold()]
        memory = _shared(last, owner)
        if not some and not memory:
            print("No such owner. Without --owner all of them are shown.")
        for row in some:
            print(f"\n{row['owner']}: {disk.gb(row['size'])} GB")
            for one in row["folders"]:
                when = (
                    f", newest file {datetime.fromtimestamp(one['newest']):%-d %b %Y}"
                    if one["newest"]
                    else ""
                )
                print(f"  {disk.gb(one['size']):>5}  {_short(one['path'], home)}{when}")
        return
    since = f"in {days:.0f} days" if days else "grown"
    print(f"\n{'GB':>6}  {since:>10}  {'again?':<7} whose")
    for row in rows:
        size = f"{'>' if last['cut'] else ''}{disk.gb(row['size'])}"
        name = row["owner"] + (", by its own word" if row.get("told") else "")
        print(f"{size:>6}  {_more(of, row['owner']):>10}  {row['again']:<7} {name}")
        if row["owner"] == disk_look.NOBODY:
            for one in _beside(row["folders"], home)[:8]:
                print(
                    f"{'':>27}  {disk.gb(one['size']):>5}  {_short(one['path'], home)}"
                )
    if last["closed"] >= _LEAST:
        size = disk.gb(last["closed"])
        name = "Not read, because the time ran out" if last["cut"] else disk_look.CLOSED
        print(f"{size:>6}  {_more(of, disk_look.CLOSED):>10}  {'':<7} {name}")
        shown = ", ".join(last["closed_folders"][:6])
        rest = len(last["closed_folders"]) - 6
        more = f" and {rest} more" if rest > 0 else ""
        if shown:
            print(f"{'':>27}  {shown}{more}")
    _shared(last, None)
    _cleaners(config, now)
    if last["cut"]:
        print(
            "\n> means at least: the time ran out, and owners can be missing. "
            "`harness disk look --minutes 60` reads on longer."
        )
    print(
        '\nagain? says whether it can be made or fetched again. The folders of one owner: harness disk --owner "NAME". '
        "What may go from the temporary folder: harness disk clean"
    )


def _shared(last: Mapping[str, Any], owner: str | None) -> bool:
    shared = last.get("shared")
    if not shared:
        return False
    rows = shared["folders"]
    if owner is not None:
        rows = [
            row
            for row in rows
            if owner.casefold() in row["owner"].casefold()
            or owner.casefold() in row.get("thread", "").casefold()
        ]
        if not rows:
            return False
    print("\nShared memory in /dev/shm (separate from disk)")
    for problem in dict.fromkeys(shared["trouble"]):
        print(f"  {problem}")
    for row in rows:
        who = row["owner"]
        if row.get("thread") and row["thread"] != who:
            who += f" ({row['thread']})"
        status = "idle for a day" if row.get("idle") else row["why"]
        suffix = f", {status}" if status else ""
        print(f"  {disk_shm.amount(row['size']):>10}  {row['path']}  {who}{suffix}")
    if owner is None and "used" in shared:
        other = max(0, shared["used"] - sum(row["size"] for row in rows))
        print(
            f"  {disk_shm.amount(shared['used'])} in use, including {disk_shm.amount(other)} outside the folders counted above."
        )
    return True


def _cleaners(config: paths.HarnessPaths, now: float) -> None:
    rows = sorted(disk_cleaners.read(config).items())
    if rows:
        print("\nWho cleans up")
    for name, row in rows:
        when = f"{datetime.fromtimestamp(row['at']):%-d %b %H:%M}"
        ever = (
            f", removed something last on {datetime.fromtimestamp(row['removed_at']):%-d %b}"
            if row["removed_at"]
            else ", has found nothing to remove yet"
        )
        left = f", {disk.gb(row['could'])} GB could go" if row["could"] else ""
        why = f". It refuses: {row['refused']}" if row["refused"] else ""
        print(f"  {name}: ran {when}{ever}{left}{why}")


def _short(path: str, home: str) -> str:
    return "~" + path[len(home) :] if f"{path}/".startswith(f"{home}/") else path


def _beside(rows: Sequence[Mapping[str, Any]], home: str) -> list[Mapping[str, Any]]:
    """The folders that lie beside each other, without those inside of one that is named already."""
    found: list[Mapping[str, Any]] = []
    for row in rows:
        inside = any(row["path"].startswith(f"{one['path']}/") for one in found)
        if row["path"] not in (home, "/") and not inside:
            found.append(row)
    return found


def _more(of: Mapping[str, int], owner: str) -> str:
    grown = of.get(owner)
    if grown is None:
        return ""
    return f"{'+' if grown > 0 else '-' if grown < 0 else ''}{disk.gb(abs(grown))}"


def _cleaned(args: argparse.Namespace, config: paths.HarnessPaths) -> int:
    if args.gone:
        known = disk_cleaners.retire(config, args.name)
        print("Forgotten." if known else "Nobody knows a cleaner of this name.")
        return 0
    if args.every is None:
        raise HarnessError("disk_cleaner_invalid")
    disk_cleaners.report(
        config,
        args.name,
        time.time(),
        every=args.every,
        removed=disk_cleaners.amount(args.removed),
        could=disk_cleaners.amount(args.could),
        refused=args.refused,
    )
    return 0


def _clean(args: argparse.Namespace, config: paths.HarnessPaths) -> int:
    if args.apply:
        done = disk_clean.clean(config)
        if args.json:
            print(json.dumps({"schema": 1, **done._asdict()}))
            return int(bool(done.refused))
        left = f" {disk.gb(done.left)} GB could not be removed." if done.left else ""
        print(f"Removed: {disk.gb(done.gone)} GB.{left}")
        if done.refused:
            print(f"Then it stopped: {done.refused}.", file=sys.stderr)
        return int(bool(done.refused))
    may: dict[str, tuple[int, int]] = {}
    stay: list[disk_clean.Folder] = []
    for one in disk_clean.found(config):
        if not one.why:
            count, size = may.get(one.kind, (0, 0))
            may[one.kind] = count + 1, size + one.size
        elif one.why != disk_clean.LATELY:
            stay.append(one)
    if args.json:
        rows = {kind: {"folders": n, "size": size} for kind, (n, size) in may.items()}
        kept = [one._asdict() for one in stay]
        print(json.dumps({"schema": 1, "may_go": rows, "stay": kept}))
        return 0
    print(f"May go: {disk.gb(sum(size for _, size in may.values()))} GB")
    for kind, (count, size) in may.items():
        print(f"{disk.gb(size):>6}  {disk_clean.KINDS[kind]}, {count:,}")
    if stay:
        print("Old enough, and stays all the same")
    for one in sorted(stay, key=lambda one: -one.size)[:10]:
        print(f"{disk.gb(one.size):>6}  {one.path}: {one.why}")
    print("The timer removes this every hour. At once: `harness disk clean --apply`.")
    return 0


def _hourly(args: argparse.Namespace, config: paths.HarnessPaths) -> int:
    if args.now:
        from . import always, hourly

        if disk_night.hourly(config) is not None:
            # The one time of the night in which nobody needs the machine. It says itself what went wrong, at the next session.
            always.nightly(config)
        # The listener does it, an hour after the last one. This is for when that is dead.
        hourly.tell()
    elif args.apply:
        disk_night.apply()
        print(
            "On: every hour a reading and the leftovers, and each night a look at the whole disk."
        )
    elif args.remove:
        print(
            "The timer is off and removed."
            if disk_night.remove(config)
            else "No timer."
        )
    else:
        print(disk_night.shown())
        print(
            f"State: {disk_night.timer()}. Each installation sets it. At once: --apply."
        )
    return 0
