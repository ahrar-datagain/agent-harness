"""Who works on a ticket, said on the ticket itself: the thread and the number of its machine, in a field of Colophon."""

from collections.abc import Mapping
from typing import Any, cast

from harness_core import colophon_tickets


def holder(issue: Mapping[str, Any]) -> dict[str, str]:
    """The conversation that works on the ticket. Empty without one, or with one that nobody can be found by."""
    found: object = issue
    for name in "current_worker", "conversation":
        if not isinstance(found, Mapping):
            return {}
        found = cast(Mapping[str, object], found).get(name)
    if not isinstance(found, Mapping):
        return {}
    named = cast(Mapping[str, Any], found)
    return dict(named) if colophon_tickets.takes_conversation(named) else {}
