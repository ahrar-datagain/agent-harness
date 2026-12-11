"""The harness_guardd package imports from the installed workspace."""

import harness_guardd


def test_harness_guardd_imports() -> None:
    assert harness_guardd.__name__ == "harness_guardd"
