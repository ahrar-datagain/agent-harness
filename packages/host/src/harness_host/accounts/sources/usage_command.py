"""A usage document from a command: the configured argv, run at most once per check in its own session, killed whole
at its limit. Its standard output must be one usage document; anything else is refused."""

from collections.abc import Callable, Sequence

from harness_host.accounts.proc import ProcResult, run
from harness_host.accounts.sources.usage_doc import (
    DocProblem,
    UsageDoc,
    parse_usage_doc,
)

# A usage tool may ask a vendor once per account, each with its own limit; a check has 60 s in all, so the command
# gets at most this, and never more than the check has left.
COMMAND_TIMEOUT_S = 45.0


def run_usage_command(
    argv: Sequence[str],
    *,
    deadline: float,
    now_monotonic: Callable[[], float],
    runner: Callable[..., ProcResult] = run,
) -> UsageDoc | DocProblem:
    left = deadline - now_monotonic()
    result = runner(tuple(argv), timeout_s=min(COMMAND_TIMEOUT_S, left - 5))
    if result.timed_out:
        return DocProblem("usage_command_timed_out")
    if result.error == "oversize":
        return DocProblem("usage_document_too_large")
    if result.error is not None or result.returncode != 0:
        return DocProblem("usage_command_failed")
    return parse_usage_doc(result.stdout)
