"""`harness live`: what of this project is live, what is ready, what is on its way, and what went back and why.

`harness live go` brings out what is ready on the main line. It is called by itself as soon as a piece there has its reader's yes, so
nobody has to type it. By hand it says yes as well to what no reader has seen, and never to what one has refused."""

import argparse
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from harness_core import calm_git, desk, landing, live, paths, stays, workspace_policy
from harness_core.errors import HarnessError

_BEGIN = """\
This project doesn't say how it goes live, so nothing goes out by itself. In its .harness.toml, for example:

[live]
put  = "make deploy"                              # $COMMIT is what goes out
seen = "curl -fsS https://example.org/version"    # prints the commit that is live
back = "make rollback"                            # $LIVE is what was there before
look = "make look"                                # prints a line for each thing that is wrong, and ends with 1 then
yes  = "nobody"                                   # or "lead" or "person"

More: docs/live.md of the harness."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="harness live", description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path())
    parser.add_argument("--json", action="store_true")
    those = parser.add_subparsers(dest="action")
    go = those.add_parser("go", help="Bring out what is ready on the main line.")
    go.add_argument("--by-itself", action="store_true", help="As the harness calls it: only what has its reader's yes.")  # fmt: skip
    go.add_argument("--unseen", action="store_true", help="You have looked yourself: send it even if nobody can go its main ways. That is written down.")  # fmt: skip
    go.add_argument("--ahead", action="store_true", help="As the harness calls it while the last version is watched: look at the next one, and send nothing.")  # fmt: skip
    go.add_argument("--lands", action="store_true", help="As the harness calls it when a piece has its reader's yes: put it on the main line.")  # fmt: skip
    yes = those.add_parser("yes", help="Yes to the version that waits for one.")
    no = those.add_parser("no", help="No to it, and why.")
    yes.add_argument("id", nargs="?", default="", metavar="LIVE-ID")
    no.add_argument("id", metavar="LIVE-ID")
    no.add_argument("why", nargs="+")
    return parser


def _root(at: Path) -> Path:
    """The main checkout. Whoever asks may stand in a worktree."""
    try:
        store = calm_git.look(at, "rev-parse", "--path-format=absolute", "--git-common-dir")  # fmt: skip
    except HarnessError:
        raise HarnessError("live_no_repository") from None
    git = Path(store.decode().rstrip("\n"))
    return git.parent if git.name == ".git" else git


def _me() -> str:
    try:
        return desk.me()[1]
    except HarnessError:
        return "somebody at a shell"


def run(argv: Sequence[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.action == "go" and args.unseen and args.by_itself:
        # What runs by itself has looked at nothing.
        parser.error("--unseen is only for whoever has looked themselves")
    config, root = paths.resolve(), _root(args.workspace)
    if not workspace_policy.load_section(root, live.SECTION):
        print(json.dumps({"live": None}) if args.json else _BEGIN)
        # Whoever asked for more than a look got nothing.
        return 2 if args.action and not getattr(args, "by_itself", False) else 0
    if args.action == "go":
        return _go(
            config,
            root,
            by_itself=args.by_itself,
            ahead=args.ahead,
            lands=args.lands,
            unseen=args.unseen,
            as_json=args.json,
        )
    if args.action in ("yes", "no"):
        who = _me()
        one = live.answer(config, root, args.id, who, " ".join(getattr(args, "why", ())))  # fmt: skip
        if args.action == "yes":
            live.begin(root)
        print(json.dumps(asdict(one)) if args.json else f"{one.key} {one.new[:9]}: {'it goes out now' if args.action == 'yes' else 'it stays where it is'}.")  # fmt: skip
        return 0
    found, lines = live.shown(config, root, time.time())
    print(json.dumps(found, ensure_ascii=False, indent=1) if args.json else "\n".join(lines))  # fmt: skip
    return 0


def _go(config: paths.HarnessPaths, root: Path, *, by_itself: bool, ahead: bool, lands: bool, unseen: bool, as_json: bool) -> int:  # fmt: skip
    how = live.plan(root)
    if not live.mine(config, how):
        on = how.on or "the machine that keeps the commits of all"
        print(f"This project goes live from {on}: `harness handed run --on {how.on or 'MACHINE'} -- harness live go`.", file=sys.stderr)  # fmt: skip
        return 3
    by = "by itself" if by_itself else _me()
    # It watches what it brings out, and that can be the harness: then its own files are exchanged while it runs.
    stays.load("harness_core", "harness_cli")
    try:
        if lands:
            landing.Lands(config, root).all()
            print("\n".join(live.shown(config, root, time.time())[1]))
            return 0
        if ahead:
            one = live.Go(root, by).ahead()
            print("\n".join(live.shown(config, root, time.time())[1]))
            return 1 if one and one.state == live.NOT_OUT else 0
        done = live.Go(root, by, by_hand=not by_itself, unseen=unseen).all()
    except live.Unseen as exc:
        print(f"Nobody can see what is live, so nothing goes out: {exc.said}", file=sys.stderr)  # fmt: skip
        return 1
    if as_json:
        print(json.dumps([asdict(one) for one in done], ensure_ascii=False, indent=1))
    for one in () if as_json else done:
        print(f"{one.key} {one.new[:9]} {one.title}: {one.state}." + (f" {one.why}" if one.why else ""))  # fmt: skip
        for note in (*one.steps, *one.notes):
            print(f"  {note}")
    if not done and not as_json:
        print("\n".join(live.shown(config, root, time.time())[1]))
    return 0 if all(one.state == live.LIVE for one in done) else 1
