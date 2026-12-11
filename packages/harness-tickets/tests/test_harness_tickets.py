"""The harness_tickets package imports from the installed workspace."""

import harness_tickets


def test_harness_tickets_imports() -> None:
    assert harness_tickets.__name__ == "harness_tickets"
