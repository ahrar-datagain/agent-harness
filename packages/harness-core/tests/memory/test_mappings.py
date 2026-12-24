"""The memory modules are found by `harness verify` through the workspace's test mappings, not by file name."""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]


def test_every_memory_module_is_mapped_to_tests_that_exist() -> None:
    mappings: dict[str, list[str]] = tomllib.loads(
        (ROOT / ".harness.toml").read_text()
    )["verify"]["mappings"]
    package = ROOT / "packages/harness-core/src/harness_core/memory"
    sources = sorted(
        path.relative_to(ROOT).as_posix()
        for path in package.glob("*.py")
        if path.name != "__init__.py"
    )
    sources.append("packages/harness-cli/src/harness_cli/memory.py")
    # A module with no mapping would be reported "untested" and changed without any test run.
    assert [source for source in sources if not mappings.get(source)] == []
    targets = {target for source in sources for target in mappings[source]}
    assert [target for target in sorted(targets) if not (ROOT / target).is_file()] == []
