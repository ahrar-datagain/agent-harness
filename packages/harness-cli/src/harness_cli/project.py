"""`harness project add`: another name for `harness tk setup`."""

import sys
from collections.abc import Sequence


def run(argv: Sequence[str]) -> int:
    from harness_tickets.cli import run as tickets

    if argv[:1] != ["add"]:
        print("usage: harness project add ...", file=sys.stderr)
        return 0 if {"-h", "--help"} & {*argv} else 2
    return tickets(["setup", *argv[1:]])
