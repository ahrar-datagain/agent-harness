import argparse
import json
import os
import signal
import sys
import textwrap
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from types import FrameType
from typing import Any

from harness_core import (
    calm_git,
    handed,
    paths,
    screen,
    ways,
    ways_first,
    ways_found,
    ways_try,
    words,
)
from harness_core.errors import HarnessError
from harness_core.run_service import Stop
from harness_core.ways_go import ASKED, UNASKED

_BEGIN = """\
This project names no ways yet. A way is one command that does what people do here every day, and leaves in $OUT what came out.
Put three to twenty into .harness.toml: [ways], then for each NAME = "COMMAND". A program that has to run also needs start = "COMMAND".
Then `harness ways run` compares what is live with HEAD. More: docs/ways.md of the harness."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="harness ways",
        description="`harness ways`: the main ways of this project and how each came out last. `harness ways run` goes them on the old and on the\nnew version, and says for each in one line what is different and whether anybody had asked for that. `harness ways last` shows every\nline that was different in the last run. `harness ways try BASE..TIP` lays both out for somebody who uses them by hand.",
    )
    parser.add_argument("--workspace", type=Path, default=Path())
    parser.add_argument("--json", action="store_true")
    those = parser.add_subparsers(dest="action")
    run = those.add_parser("run", help="Go the ways on both versions and compare.")
    run.add_argument("names", nargs="*", help="Only these ways.")
    run.add_argument("--old", default="", metavar="COMMIT", help="Instead of what is live.")  # fmt: skip
    run.add_argument("--new", default="HEAD", metavar="COMMIT")
    run.add_argument("--wish", default="", help="What somebody asked for, in their words. Otherwise the tickets that the commits name.")  # fmt: skip
    run.add_argument("--keep", type=Path, metavar="FOLDER", help="A new folder for all that came out.")  # fmt: skip
    use = those.add_parser("try", help="Both versions ready to be used by hand, and what the new one answers differently.")  # fmt: skip
    use.add_argument("range", metavar="BASE..TIP")
    last = those.add_parser("last", help="Every line that was different in the last run, and what was said of it.")  # fmt: skip
    last.add_argument("commit", nargs="?", default="", help="The last run with this one as the new version.")  # fmt: skip
    last.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return parser


def run(argv: Sequence[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        top = calm_git.look(args.workspace, "rev-parse", "--show-toplevel")
    except HarnessError:
        raise HarnessError("ways_no_repository") from None
    root = Path(top.decode().rstrip("\n"))
    if args.action is None:
        return _last(root, as_json=args.json)
    if args.action == "last":
        return _lines(ways.last(root, args.commit), as_json=args.json)
    if args.action == "run" and args.keep and args.keep.exists():
        parser.error("--keep needs a new folder")
    stop = Stop()

    def cancel(_number: int, _frame: FrameType | None) -> None:
        stop.by_signal()

    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, cancel)

    if args.action == "try":
        print(ways_try.lay(root, args.range, os.getenv("T3CODE_THREAD_ID", ""), stop))
        return 0

    def tell(text: str) -> None:
        handed.room(text if " wait " in text else "")
        print(f"[ways] {text}", file=sys.stderr, flush=True)

    try:
        done = ways.run(root, args.old, args.new, args.wish, only=args.names, keep=args.keep, stop=stop, tell=tell)  # fmt: skip
    finally:
        handed.room("", over=True)
    if args.json:
        print(json.dumps(ways.shown(done), ensure_ascii=False, indent=1))
        return 0 if done.good else 1
    how = f" ({done.live})" if done.live else ""
    where = f", on {done.on}" if done.on else f", here ({done.here})" if done.here else ""  # fmt: skip
    print(f"Old {done.old[:9]}{how}, new {done.new[:9]}. {done.seconds:.0f} s{where}, {done.tokens:,} tokens.")  # fmt: skip
    if done.why:
        print(done.why)
    for way in done.ways:
        _say(way.name, way.state, way.said, way.notes)
    if any(len(way.differences) > 1 for way in done.ways):
        print(f"Every line that is different: harness ways last {done.new[:9]}")
    return 0 if done.good or done.old == done.new else 1


def _lines(row: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(row, ensure_ascii=False, indent=1))
        return 0
    when = words.told_at(row["at"])
    print(f"Old {row['old'][:9]}, new {row['new'][:9]}. {when}, {row['seconds']:.0f} s" + (f", on {row['on']}." if row.get("on") else "."))  # fmt: skip
    if row["why"]:
        print(row["why"])
    for name, way in row["ways"].items():
        its = [f"{screen.line(ways.difference(one).line(), 900)}\n    {one['is']}" + (f": {screen.line(one['why'])}" if one["why"] else "") for one in way.get("differences", ())]  # fmt: skip
        said = "" if its else way["said"]
        if left := way.get("left_out"):
            its.append(f"and {left} more, which were not kept")
        if "differences" not in way and way["state"] in (UNASKED, ASKED):
            its.append("This run is from before every line was kept.")
        _say(name, way["state"], said, [*its, *way["notes"]])
    return 0


def _say(name: str, state: str, said: str, notes: Sequence[str]) -> None:
    loud = state.upper() if state in ways.BAD else state
    print(f"  {name}: {loud}" + (f" · {said}" if said else ""))
    for note in notes:
        print(textwrap.indent(note, "      "))


def _propose(root: Path) -> None:
    """The ways that are found in the code, as something to begin with. The first who asks waits until they are."""
    with suppress(HarnessError, OSError):
        ways_found.keep(root)
    if found := ways_found.ways(root):
        print("These are found in its code. Take those that would be missed first, each from its first door to its last one:")  # fmt: skip
    for way in found:
        doors = [step["label"] for step in way["steps"] if step["kind"] not in ("job", "event", "call")]  # fmt: skip
        print(f"  {way['id']}: {' > '.join(map(screen.line, doors))}")


def _last(root: Path, *, as_json: bool) -> int:
    named, rows = ways.named(root), ways.rows(root)
    last: dict[str, dict[str, object]] = {}
    for row in rows:
        for name, one in row["ways"].items():
            last[name] = {**one, "at": row["at"], "new": row["new"]}
    if as_json:
        found = ways_found.ways(root)
        left = ways_first.not_gone(root, named.ways.values(), found)
        print(json.dumps({"ways": named.ways, "last": last, "runs": len(rows), "found": found, "not_gone": left}, ensure_ascii=False, indent=1))  # fmt: skip
        return 0
    if not named.ways:
        print(_BEGIN)
        _propose(root)
        if often := ways_first.often(root, paths.resolve().state):
            print("What agents ran here most often, with the number of pieces of work: " + ", ".join(f"{one} ({n})" for one, n in often))  # fmt: skip
        return 0
    for name, command in named.ways.items():
        if one := last.get(name):
            when = words.told_at(float(str(one["at"])))
            _say(name, str(one["state"]), f"{when}, {str(one['new'])[:9]}" + (f" · {one['said']}" if one["said"] else ""), [])  # fmt: skip
        else:
            _say(name, "not gone yet", command, [])
    if left := ways_first.not_gone(root, named.ways.values(), ways_found.ways(root)):
        print(f"Found in the code, and no run goes it: {'; '.join(left)}. Their steps: harness where --ways")  # fmt: skip
    print("Go them: harness ways run")
    return 0
