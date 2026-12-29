import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from harness_core import needs, screen, where


def _parts(found: dict[str, Any], working: Sequence[dict[str, Any]]) -> str:
    said = [f"{screen.name(found['project'])} at {found['commit']}: {found['files']:,} files in {len(found['parts'])} parts"]  # fmt: skip
    if found["alone"]:
        said[0] += f", and {found['alone']} that belong to none"
    for part in sorted(found["parts"], key=lambda part: -part["lines"]):
        week = part["week"].get("commits", 0)
        said.append(f"\n{part['id']:2}. {part['name']}  ({part['files']} files, {part['lines']:,} lines, {week} changes in 7 days)")  # fmt: skip
        said += [f"    {part['does']}"] if part["does"] else []
        said += [f"    In it: {', '.join(part['within'])}"] if part["within"] else []
        said += [f"    At work: {screen.line(one['title'], 90)} ({screen.line(one['state'])})" for one in working if part["id"] in one["parts"]]  # fmt: skip
    if why := found["named"].get("why_not"):
        said.append(f"\nSome names come from folders for now ({why}). The model will be asked again.")  # fmt: skip
    return "\n".join(said)


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="harness where",
        description='`harness where "a few words"`: the places of this program that a wish is about, with their code, who uses them and what they use.\nWith `--show FILE:NAME` one place whole, with `--parts` what the program consists of and who is at work in which part, and with `--ways`\nwhat happens in it from one end to the other.',
        allow_abbrev=False,
    )
    parser.add_argument("words", nargs="*", help="what you want to change or find")
    parser.add_argument(
        "--show",
        metavar="FILE:NAME",
        help="one place whole, with everything that uses it. :NAME looks in all files",
    )
    parser.add_argument(
        "--parts",
        action="store_true",
        help="the parts of the program, what changed there this week, and who works there now",
    )
    parser.add_argument(
        "--ways",
        action="store_true",
        help="the ways through the program, step by step, with the data that each step reads and changes",
    )
    parser.add_argument(
        "--repo", type=Path, default=Path(), metavar="FOLDER", help="another checkout"
    )
    parser.add_argument(
        "--files", action="store_true", help="list files with their descriptions"
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if bool(args.words) + bool(args.show) + args.parts + args.ways + args.files != 1:
        parser.error(
            'say one of these: "a few words", --show FILE:NAME, --parts, --ways, --files'
        )
    root = args.repo.resolve()
    try:
        if not needs.fits("harness where", root):
            print(f"{needs.lacks('harness where', root)} Search with `git grep`.", file=sys.stderr)  # fmt: skip
            return 1
        if args.files:
            from harness_core import where_picture

            with where.opened(root) as maps:
                lines = {f"{one.repo.name}/{p}" if len(maps) > 1 else p: line for one in maps for p, line in where_picture.descriptions(one, note=True).items()}  # fmt: skip
                data = {"files": lines}
                text = "\n".join(
                    screen.name(p) + (f" — {line}" if line else "")
                    for p, line in lines.items()
                )
        elif args.ways:
            from harness_core import ways_found

            data, text = (ways_found.data(root), "") if args.json else ({}, ways_found.told(root))  # fmt: skip
        elif args.parts:
            parts, working = where.parts(root), where.working(root)
            data, text = {**parts, "working": working}, _parts(parts, working)
        else:
            with where.opened(root) as maps:
                if args.show:
                    found = where.show(maps, args.show)
                    data, text = where.data(maps, found), where.shown(found)
                else:
                    found, also = where.look(maps, " ".join(args.words))
                    data, text = where.data(maps, found, also), where.text(maps, found, also, root=root)  # fmt: skip
                data["ways"] = where.ways_at(root, [where.at(one) for one in found])
    except where.NoAnswer as exc:
        print(exc.why, file=sys.stderr)
        return 1
    print(json.dumps(screen.data(data)) if args.json else text)
    return 0
