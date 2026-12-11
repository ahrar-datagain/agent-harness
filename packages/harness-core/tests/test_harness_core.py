"""The harness_core package imports from the installed workspace."""

import harness_core


def test_harness_core_imports() -> None:
    assert harness_core.__name__ == "harness_core"
