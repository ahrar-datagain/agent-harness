"""The version check is scoped to executable harness strings."""

from pathlib import Path

import pytest

from harness_core import sensors

RULE = "arch.hardcoded_model_version"
SOURCE = "packages/harness-core/src/harness_core/consult.py"


def scan(
    root: Path, rel: str, source: str, config: sensors.SensorConfig | None = None
) -> list[sensors.SensorFinding]:
    file = root / rel
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source)
    return sensors.scan_paths(root, [rel], config=config)


@pytest.mark.parametrize(
    "slug",
    [
        "gpt-5.4",
        "codex/gpt-6.3-astra",
        "claude-opus-4-6",
        "claude-fable-5.2",
        "gemini-4-neon",
        "grok-4.7",
        "mai-code-2-flash",
        "kimi-k3.1-pro",
        "o5-mini",
    ],
)
def test_harness_source_rejects_literal_versions(tmp_path: Path, slug: str) -> None:
    findings = scan(tmp_path, SOURCE, f"# {slug}\nDEFAULT = dict(model={slug!r})\n")
    assert len(findings) == 1
    finding = findings[0]
    assert (finding.rule, finding.line, finding.severity) == (RULE, 2, "error")
    assert "harness roster" in finding.fix


def test_ignore_docstrings_comments_and_line_selectors(tmp_path: Path) -> None:
    assert not scan(
        tmp_path,
        SOURCE,
        '''"""Example gpt-5.4"""
# claude-opus-4-6
class Guide:
    """gemini-4-neon"""
    def example(self):
        """claude-opus-5.5"""
        return ["claude-opus","gpt-astra","gemini-neon","default","Claude Code 2.1"]
''',
    )


@pytest.mark.parametrize(
    "rel",
    [
        "app/model.py",
        "docs/guide.py",
        "tests/test_targets.py",
        "evals/runner.py",
        "packages/harness-core/src/harness_core/tests/models.py",
        "packages/harness-core/src/harness_core/evals/case.py",
        "packages/harness-core/src/harness_core/test_policy.py",
        "packages/harness-core/src/harness_core/docs/demo.py",
    ],
)
def test_exempt_even_with_test_scanning(tmp_path: Path, rel: str) -> None:
    assert not scan(
        tmp_path, rel, 'target="gpt-5.4"', sensors.SensorConfig(check_tests=True)
    )


def test_opt_out_and_scope(tmp_path: Path) -> None:
    path = "src/harness_cli/roster.py"
    source = 'return_value=["--model","gpt-5.4"]'
    assert [f.rule for f in scan(tmp_path, path, source)] == [RULE]
    assert not scan(
        tmp_path, path, source, sensors.SensorConfig(disabled_rules=frozenset({RULE}))
    )
    assert not scan(
        tmp_path,
        path,
        source,
        sensors.SensorConfig(ignore_globs=("src/harness_cli/*",)),
    )
