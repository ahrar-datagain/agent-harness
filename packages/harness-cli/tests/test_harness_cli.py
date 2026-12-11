"""The harness_cli package imports from the installed workspace."""

import harness_cli


def test_harness_cli_imports() -> None:
    assert harness_cli.__name__ == "harness_cli"
