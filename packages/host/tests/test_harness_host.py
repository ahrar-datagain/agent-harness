"""The harness_host package imports from the installed workspace."""

import harness_host


def test_harness_host_imports() -> None:
    assert harness_host.__name__ == "harness_host"
