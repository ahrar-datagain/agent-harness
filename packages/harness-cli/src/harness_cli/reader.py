"""harness reader: how many ends of turns were read in the person's place on this machine, what that cost, what the agents did with the
points it raised, and how often a person objects since it is on in every thread."""

import argparse
import json
import time
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from harness_core import paths, reader, threads, words
from harness_core.numbers import table


def _count(n: int, one: str, more: str = "") -> str:
    return f"{n:,} {one if n == 1 else more or one + 's'}"


def _listed(counts: Counter[str]) -> str:
    return ", ".join(f"{n:,} {name}" for name, n in counts.most_common())


def _numbers(rows: list[dict[str, Any]]) -> dict[str, object]:
    asked = [row for row in rows if row["model"]]
    raised = [row for row in rows if row["said"]]
    return {
        "read": len(asked),
        "tokens_in": sum(row["tokens_in"] for row in asked),
        "tokens_out": sum(row["tokens_out"] for row in asked),
        "seconds": round(sum(row["seconds"] for row in asked), 1),
        "raised": len(raised),
        "next": dict(Counter(row["next"] or "not known yet" for row in raised)),
        "no_point": dict(Counter(row["why"] for row in asked if not row["said"])),
        "not_asked": dict(Counter(row["why"] for row in rows if not row["model"])),
    }  # fmt: skip


def _objections(day: str, found: table.Number) -> str:
    """How often a person objected in the week before that day, and does since."""
    said = f"On in every thread since {table.date(day)}. Of 100 answers of a person, in all projects on all machines,"  # fmt: skip
    before = f"{table.amount(found.before)} objected in the week before ({found.cases_before:,} answers)"  # fmt: skip
    if found.before is None:
        return f"{said} nobody knows any more how many objected in the week before."
    if found.value is None:
        return f"{said} {before}. {found.sentence}"
    many = table.days_since(day, found.until)
    span = "in the week up to" if many == table.WEEK else f"in the {many} days up to" if many > 1 else "on"  # fmt: skip
    return f"{said} {before} and {table.amount(found.value)} since, {span} {table.date(found.until)} ({found.cases:,}): {found.verdict}."  # fmt: skip


def _show(rows: list[dict[str, Any]], days: int, last: int, brought: str) -> None:
    asked = [row for row in rows if row["model"]]
    raised = [row for row in rows if row["said"]]
    if not rows:
        print(f"In the last {_count(days, 'day')} no turn has ended here in a thread in which a person had written.")  # fmt: skip
        return
    print(f"Last {_count(days, 'day')} on this machine: {_count(len(asked), 'end')} of a turn read.")  # fmt: skip
    if asked:
        into, out, took = (sum(row[name] for row in asked) for name in ("tokens_in", "tokens_out", "seconds"))  # fmt: skip
        n = len(asked)
        print(f"Cost: {into:,} tokens in and {out:,} out, so {into / n:,.0f} and {out / n:,.0f} each. {took / n:.1f} seconds each.")  # fmt: skip
        worked = sum(row["next"] == reader.WORKED for row in raised)
        rest = Counter(row["next"] or "not known yet" for row in raised if row["next"] != reader.WORKED)  # fmt: skip
        print(f"{_count(len(raised), 'point')} raised, {worked} of them led to work{'. The others: ' + _listed(rest) if rest else ''}.")  # fmt: skip
    if none := Counter(row["why"] for row in asked if not row["said"]):
        print(f"No point: {_listed(none)}.")
    if off := Counter(row["why"] for row in rows if not row["model"]):
        print(f"Not asked: {_listed(off)}.")
    if brought:
        print(brought)
    zone = words.zone()
    for row in [*reversed(raised)][:last]:
        after = f" ({_count(row['steps'], 'step')})" if row["steps"] else ""
        print(f"\n{datetime.fromtimestamp(row['at'], zone):%d %b %H:%M}  {row['project'] or 'no project'}, {row['provider']}, {row['thread']}")  # fmt: skip
        print(f"  they wrote: {threads.one_line(row['theirs'], reader.QUOTED)}")
        if row["its"]:
            print(f"  the message: {threads.one_line(row['its'], reader.QUOTED)}")
        print(f"  then: {row['next'] or 'not known yet'}{after}")


def run(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="harness reader", description=__doc__, allow_abbrev=False)  # fmt: skip
    parser.add_argument("--days", type=int, default=30, help="how far back, 30 if left out")  # fmt: skip
    parser.add_argument("--last", type=int, default=10, help="so many points in full, 10 if left out")  # fmt: skip
    parser.add_argument("--json", action="store_true", help="the numbers and every row")
    args = parser.parse_args(argv)
    days = max(1, args.days)
    config = paths.resolve()
    rows = reader.rows(config.state, time.time() - days * reader.DAY_S)
    found = table.around(config, reader.IN_ALL)
    if args.json:
        brought = {"in_all_since": reader.IN_ALL, "objections": found._asdict() if found else None}  # fmt: skip
        print(json.dumps({"schema": 1, "days": days, **_numbers(rows), **brought, "rows": rows}, ensure_ascii=False))  # fmt: skip
    else:
        _show(
            rows,
            days,
            max(0, args.last),
            _objections(reader.IN_ALL, found) if found else "",
        )
    return 0
