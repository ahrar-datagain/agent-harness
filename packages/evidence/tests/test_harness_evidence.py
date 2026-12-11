"""The harness_evidence package imports from the installed workspace."""

import harness_evidence


def test_harness_evidence_imports() -> None:
    assert harness_evidence.__name__ == "harness_evidence"
