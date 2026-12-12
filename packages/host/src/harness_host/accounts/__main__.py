"""python -m harness_host.accounts: the read-only account planner.

    run --dry-run --policy FILE --log FILE [--once | --checks N]   check every check_s (and at resets); log only
    plan --check FILE                                               validate a policy file
    plan --hours 24 --policy FILE [--log FILE]                      the projected switches (a projection)

Every source is configured in the policy's `[<provider>.sources]` tables; `--t3-home` only moves T3's data folder.

Exit codes: 0 done; 1 the policy is invalid; 2 no valid policy or inaccessible log; 64 a usage error, or `run` without
--dry-run (this tool never switches or nudges); 75 another runner holds the log.
"""

import argparse
import datetime as dt
import math
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from harness_host.accounts._jsonish import obj, text
from harness_host.accounts.inputs import read_input
from harness_host.accounts.planner import InUse, plan
from harness_host.accounts.policy import (
    MAX_POLICY_BYTES,
    PolicyError,
    PolicyKeeper,
    load_policy,
    resolve_untils,
)
from harness_host.accounts.projection import project, render
from harness_host.accounts.readings import ReadingBook
from harness_host.accounts.runner import (
    Env,
    HistoryTooLarge,
    collect,
    describe,
    log_records,
    run_dry,
    state_from_records,
)
from harness_host.accounts.sources.t3cache import t3_home


def _env(args: argparse.Namespace) -> Env:
    return Env(t3_home=Path(args.t3_home) if args.t3_home else t3_home())


def cmd_run(args: argparse.Namespace) -> int:
    if not args.dry_run:
        print(
            "accounts: this tool only runs with --dry-run; it never switches an account or nudges a thread",
            file=sys.stderr,
        )
        return 64
    max_checks = 1 if args.once else args.checks
    return run_dry(
        Path(args.policy),
        Path(args.log),
        _env(args),
        max_checks=max_checks,
        on_record=lambda r: print(
            f"{r.get('at')} check {r.get('check')}: {describe(r)}", flush=True
        ),
    )


def cmd_check(path: Path) -> int:
    try:
        policy = load_policy(read_input(path, MAX_POLICY_BYTES))
    except OSError:
        print("accounts: the policy file cannot be read", file=sys.stderr)
        return 2
    except PolicyError as error:
        for problem in error.problems:
            print(f"invalid: {problem.render()}")
        return 1
    counts = ", ".join(
        f"{p.name} {len(p.accounts)} ({p.mode}, {'sources' if p.sources else 'NO sources'})"
        for p in policy.providers
    )
    print(f"valid: {counts}; sha256 {policy.sha256[:16]}")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    if args.check:
        return cmd_check(Path(args.check))
    if not args.policy:
        print("accounts: plan needs --check FILE, or --policy FILE", file=sys.stderr)
        return 64
    if not math.isfinite(args.hours * 3600) or args.hours <= 0:
        print("accounts: --hours must be finite and positive", file=sys.stderr)
        return 64
    keeper = PolicyKeeper(Path(args.policy))
    reload = keeper.reload()
    if reload.policy is None:
        for problem in reload.problems:
            print(f"invalid: {problem.render()}")
        return 1 if reload.problems else 2
    if args.log:
        try:
            records = log_records(Path(args.log))
            state = state_from_records(records)
            in_use, at = _newest_in_use(records)
        except HistoryTooLarge as exc:
            print(exc, file=sys.stderr)
            return 2
        except OSError:
            print("accounts: the log cannot be read safely", file=sys.stderr)
            return 2
        now = at if at is not None else time.time()
        policy, _ = resolve_untils(reload.policy, state.pins, now)
        book = state.book
    else:
        now = time.time()
        policy, _ = resolve_untils(reload.policy, {}, now)
        env = _env(args)
        collected = collect(policy, env, now, time.monotonic() + env.budget_s)
        book, in_use = ReadingBook().add(collected.readings), collected.in_use
    result = plan(policy, book, in_use, now)
    when = dt.datetime.fromtimestamp(now, policy.tz).strftime("%a %d %b %H:%M")
    print(f"as of {when}:")
    for d in result.decisions:
        print(
            f"  now  {d.provider}: {d.action} {d.account or ''} ({d.reason})".rstrip()
        )
    steps, complete = project(policy, book, in_use, now, args.hours)
    print(render(steps, complete, policy.tz))
    return 0


def _newest_in_use(
    records: list[dict[str, object]],
) -> tuple[dict[str, InUse], float | None]:
    for rec in reversed(records):
        out: dict[str, InUse] = {}
        for k, v in (obj(rec.get("in_use")) or {}).items():
            o = obj(v)
            if o is not None:
                out[k] = InUse(
                    text(o.get("account")),
                    o.get("certain") is True,
                    text(o.get("source")) or "log",
                )
        at = rec.get("at_epoch")
        return out, float(at) if isinstance(at, int | float) and not isinstance(
            at, bool
        ) else None
    return {}, None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m harness_host.accounts",
        description="The read-only account planner.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="the check loop (dry run only)")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--policy", required=True)
    r.add_argument("--log", required=True)
    group = r.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true")
    group.add_argument("--checks", type=int, default=None)
    r.add_argument(
        "--t3-home",
        default=None,
        help="T3's data folder (default: $T3CODE_HOME or ~/.t3)",
    )
    p = sub.add_parser("plan", help="validate a policy, or project the next hours")
    p.add_argument("--check", default=None)
    p.add_argument("--policy", default=None)
    p.add_argument("--hours", type=float, default=24.0)
    p.add_argument(
        "--log", default=None, help="plan from the dry run's log instead of reading now"
    )
    p.add_argument("--t3-home", default=None)
    args = parser.parse_args(argv)
    if args.command == "run":
        if args.checks is not None and args.checks < 1:
            parser.error("--checks must be at least 1")
        return cmd_run(args)
    return cmd_plan(args)


if __name__ == "__main__":
    sys.exit(main())
