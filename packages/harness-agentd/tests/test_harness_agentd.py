"""The harness_agentd package imports from the installed workspace."""

import harness_agentd


def test_harness_agentd_imports() -> None:
    assert harness_agentd.__name__ == "harness_agentd"
