import argparse
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from harness_core import calm_git, desk, landing, live, live_setup, paths, stays, workspace_policy
from harness_core.errors import HarnessError

if TYPE_CHECKING:
    from harness_core import live_route

_BEGIN = """\
This project doesn't say how it goes live. Nothing goes out by itself.
For staging and production, use `harness live prepare --help`. For one target, set .harness.toml like this

[live]
put  = "git push REMOTE $COMMIT:refs/heads/main"        # $COMMIT is what goes out
seen = "curl -fsS https://example.org/version"    # prints the commit that is live
back = "git push -f REMOTE $LIVE:refs/heads/main"       # $LIVE is what was there before
look = "make look"                                # prints a line for each thing that is wrong, and ends with 1 then
yes  = "nobody"                                   # or "lead" or "person"
"""


_STAGING = """\
To stage a release, have the project lead open their desk, supply the settings
in .harness.toml and run `harness live allow`. Approve changes there again.
The first repository controls the release. Set these keys under [live]

    line = "main"
    repositories = [".", "../second"]
    promotion = "predict"

Set line and via = "../first" in each other repository. Keep all repositories
on the same release machine. Hand in all listed repositories together
from their parent folder. Once each approved change lands, the harness
pins those exact merges or recorded squashes. The check can confirm a safe
return by printing a JSON object with name equal to RELEASE, commits equal
to COMMITS and reversible set to true. Otherwise returning needs a person.

For a project that supplies an explicit release file, set staging = "release.json"
instead. The manifest is one JSON object with a unique
name, commits (full IDs in repository order) and reversible (true only if
returning across this release is safe, including its data changes).

Required [live] check and [ways] build receive RELEASE (the name) and COMMITS
(the JSON array). Check all required jobs for the pinned commits. Build only
those commits. Print one JSON object containing name, commits and artifacts,
an ordered array of SHA256 digests of immutable builds.

For [live] put and back, RELEASE is that full object. TARGET is staging or
production. Switch the entire release atomically only if EXPECT still runs.
Use OPERATION as the idempotency key. For a production put, also enforce
the staging VISIT and health EPOCH at the switch. Refuse outdated commands.

[live] seen reports one JSON object for TARGET with release (the full object),
target, operation, status and epoch. Report ok only after a successful switch.
Change epoch at every health gap or replacement. For a pending OPERATION,
report pending until certain. If cancelled before applying, return status
absent with the old operation and fenced equal to the cancelled ID only
after making it impossible for that command to apply later.

[live] look must succeed silently. Each everyday [ways] command receives
TARGET, OPERATION, RELEASE and WAY. After exercising the running version,
print one JSON object with operation equal to OPERATION and passed equal to
WAY. Missing answers and skips cannot pass.

`harness live prepare` checks and builds. `harness live go` runs the next step.
`harness live` shows the visit to give `harness live promote VISIT` after the
ways and 15 quiet minutes. Both starts recheck the whole visit. The default
manual mode waits for a person. predict records agreement with hand starts.
automatic requires yes = "nobody" and five distinct confirmed predictions
before it can promote by itself.
"""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="harness live",
        description="`harness live`: what of this project is live, what is ready, what is on its way, and what went back and why.\n\n`harness live go` brings out what is ready on the main line. It is called by itself as soon as a piece there has its reader's yes, so\nnobody has to type it. By hand it says yes as well to what no reader has seen, and never to what one has refused.",
    )
    parser.add_argument("--workspace", type=Path, default=Path())
    parser.add_argument("--json", action="store_true")
    those = parser.add_subparsers(dest="action")
    promote = those.add_parser("promote", help="Send this checked staging visit to production.")
    promote.add_argument("visit", metavar="VISIT")
    those.add_parser(
        "prepare",
        help="Check and build the release without sending it. See --help for staging settings.",
        description=_STAGING,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    allow = those.add_parser("allow", help="As the project lead, approve the settings requested on your desk.")
    allow.add_argument(
        "--coordinate",
        nargs="?",
        const="",
        metavar="DIGEST",
        help="Preview the verified project inventory. Confirm its digest to coordinate releases. If only the guard is ready, the lead runs live go until every participant acknowledges it.",
    )
    go = those.add_parser("go", help="Bring out what is ready on the main line.")
    go.add_argument("--visit", default="", help=argparse.SUPPRESS)
    go.add_argument("--by-itself", action="store_true", help="As the harness calls it: only what has its reader's yes.")
    go.add_argument("--unseen", action="store_true", help="You have looked yourself: send it even if nobody can go its main ways. That is written down.")
    go.add_argument("--ahead", action="store_true", help="As the harness calls it while the last version is watched: look at the next one, and send nothing.")
    go.add_argument("--lands", action="store_true", help="As the harness calls it when a piece has its reader's yes: put it on the main line.")
    yes = those.add_parser("yes", help="Yes to the version that waits for one.")
    no = those.add_parser("no", help="No to it, and why.")
    yes.add_argument("id", nargs="?", default="", metavar="LIVE-ID")
    no.add_argument("id", metavar="LIVE-ID")
    no.add_argument("why", nargs="+")
    return parser


def _root(at: Path) -> Path:
    try:
        store = calm_git.look(at, "rev-parse", "--path-format=absolute", "--git-common-dir")
    except HarnessError:
        raise HarnessError("live_no_repository") from None
    git = Path(store.decode().rstrip("\n"))
    return git.parent if git.name == ".git" else git


def _me() -> str:
    try:
        return desk.me()[1]
    except HarnessError:
        return "somebody at a shell"


def _targets(config: paths.HarnessPaths) -> live_route.Delivery:
    from harness_cli import version_out

    return version_out.destinations(config)


def run(argv: Sequence[str]) -> int:
    if list(argv) == ["--project-request"]:
        from harness_core import live_route

        return live_route.serve(_targets)
    parser = _parser()
    args = parser.parse_args(argv)
    if args.action == "go" and args.unseen and args.by_itself:
        parser.error("--unseen is only for whoever has looked themselves")
    config, root = paths.resolve(), _root(args.workspace)
    if not workspace_policy.load_section(root, live.SECTION):
        print(json.dumps({"live": None}) if args.json else _BEGIN)
        return 2 if args.action and not getattr(args, "by_itself", False) else 0
    if args.action == "allow" and args.coordinate is not None:
        from harness_core import live_route

        return live_route.run(config, root, targets=_targets, commission=True, confirm=args.coordinate, as_json=args.json)
    if args.action == "allow":
        try:
            live_setup.allow(config, root)
        except (live.Unseen, desk.No) as exc:
            print(exc.said, file=sys.stderr)
            return 1
        print("The lead approved the current deployment settings.")
        return 0
    if not live_setup.permitted(config, root, live.plan(root)):
        print(json.dumps({"live": None, "wait": live_setup.WAIT}) if args.json else live_setup.WAIT)
        return 1 if args.action else 0
    how = live.plan(root)
    if args.action == "go" and args.visit and (not args.by_itself or not how.staging or args.lands):
        parser.error("a scheduled visit belongs to a staged release")
    if (how.staging or how.via) and args.action == "go" and args.lands:
        if args.unseen or args.ahead or not live.mine(config, how):
            parser.error("landing requires the release machine and no overrides")
        joins = landing.of(config, root)
        before = joins.kept.get("came_as", {})
        joins.all()
        if isinstance(joins, landing.Pulls) and before != joins.kept.get("came_as", {}):
            live.begin((root / how.via).resolve())
        return 0
    if how.via and args.action == "go" and args.by_itself and not args.ahead:
        root = (root / how.via).resolve()
        how = live.plan(root)
    if how.via:
        if not args.action:
            actual = live.seen(root)
            print(json.dumps({"live": actual, "via": how.via}) if args.json else f"Production runs {actual}. Releases go through {how.via}.")
            if not args.json:
                print("Tickets:    This commit alone cannot establish the release. See `harness live` in the release repository.")
            return 0
        print(f"This repository goes out through {how.via}.", file=sys.stderr)
        return 1
    if how.staging:
        from harness_core import files, staging

        if args.action not in (None, "prepare", "go", "promote") or not live.mine(config, how):
            print("Use `harness live prepare` on the release machine.", file=sys.stderr)
            return 1
        try:
            go = live.Go(root, _me())
            if args.action in ("go", "promote"):
                if args.action == "go" and (args.unseen or args.ahead):
                    parser.error("staging requires a full release and all checks")
                with files.exclusive_lock(go.folder / "one.lock", timeout_s=0):
                    run = staging.Stages(go)
                    view = run.work(args.visit) if args.action == "promote" else run.work(scheduled=args.visit)
            else:
                run = staging.Stages(go)
                view = run.preview(bool(args.action)) | {"staging": run.data}
        except live.Unseen as exc:
            print(exc.said, file=sys.stderr)
            return 1
        print(json.dumps(view, indent=1) if args.json else run.shown(view))
        if not args.action and not args.json:
            from harness_core import live_tickets

            print("\n".join(live_tickets.production(run, view)))
        return 0
    if args.action in ("prepare", "promote"):
        parser.error("this action requires staging settings")
    if args.action == "go" and not args.lands and live.coordinated(root):
        from harness_core import live_route

        if args.unseen:
            parser.error("a coordinated release requires all checks")
        if not args.ahead:
            return live_route.run(config, root, targets=_targets, commission=False, as_json=args.json, scheduled=args.by_itself)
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
        if args.action == "yes" and live.coordinated(root):
            from harness_core import live_route, own_changes

            try:
                holder = live_route.Project(config, own_changes.identity(root), root).authority()
                if how.yes != live.LEAD or desk.me() != holder.lead:
                    parser.error("only the current project lead may give lead approval here")
            except HarnessError:
                parser.error("use the verified lead's desk or the requested person approval")
        who = _me()
        one = live.answer(config, root, args.id, who, " ".join(getattr(args, "why", ())))
        if args.action == "yes":
            live.begin(root)
        print(json.dumps(asdict(one)) if args.json else f"{one.key} {one.new[:9]}: {'it goes out now' if args.action == 'yes' else 'it stays where it is'}.")
        return 0
    _status(config, root, args.json, tickets=not args.json)
    return 0


def _status(config: paths.HarnessPaths, root: Path, as_json: bool, *, deferred: str = "", tickets: bool = False) -> None:
    found, lines = live.shown(config, root, time.time(), tickets=tickets)
    if deferred:
        found.update(deferred=True, why=deferred)
        lines.insert(0, deferred)
    print(json.dumps(found, ensure_ascii=False, indent=1) if as_json else "\n".join(lines))


def _go(config: paths.HarnessPaths, root: Path, *, by_itself: bool, ahead: bool, lands: bool, unseen: bool, as_json: bool) -> int:
    how = live.plan(root)
    if not live.mine(config, how):
        on = how.on or "the machine that keeps the commits of all"
        print(f"This project goes live from {on}: `harness handed run --on {how.on or 'MACHINE'} -- harness live go`.", file=sys.stderr)
        return 3
    by = "by itself" if by_itself else _me()
    stays.load("harness_core", "harness_cli")
    try:
        if lands:
            landing.of(config, root).all()
            print("\n".join(live.shown(config, root, time.time())[1]))
            return 0
        if ahead:
            go = live.Go(root, by)
            one = go.ahead()
            if not go.started:
                _status(config, root, as_json, deferred="The lock for checking the next version is busy. This check did not start.")
                return 0 if by_itself else 1
            _status(config, root, as_json)
            return 1 if one and one.state == live.NOT_OUT else 0
        go = live.Go(root, by, by_hand=not by_itself, unseen=unseen)
        done = go.all()
    except live.Unseen as exc:
        print(f"Nobody can see what is live, so nothing goes out: {exc.said}", file=sys.stderr)
        return 1
    if not go.started:
        why = "The release lock is busy. This request did not start."
        if as_json:
            print(json.dumps({"deferred": True, "why": why}))
        else:
            _status(config, root, as_json, deferred=why)
        return 0 if by_itself else 1
    if as_json:
        print(json.dumps([asdict(one) for one in done], ensure_ascii=False, indent=1))
    for one in () if as_json else done:
        print(f"{one.key} {one.new[:9]} {one.title}: {one.state}." + (f" {one.why}" if one.why else ""))
        for note in (*one.steps, *one.notes, *(f"The way `{name}`: {said}" for name, said in one.asks.items()), *one.alone):
            print(f"  {note}")
    if not done and not as_json:
        _status(config, root, as_json)
    return 0 if all(one.state == live.LIVE for one in done) else 1
