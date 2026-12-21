"""The landing decision must scan Git objects using the same baseline as the range CLI."""

import subprocess
from pathlib import Path

import pytest

import harness_cli
from harness_core import land, leak, paths, radar


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=True,
        text=True,
        timeout=8,
    ).stdout.strip()


@pytest.mark.parametrize(
    "kind", ["clean", "address", "term", "secret", "removed_later"]
)
def test_range_matches_land(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(var, raising=False)
    cfg = paths.resolve()
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "dev@example.org")
    for marker in [
        "packages/harness-cli/pyproject.toml",
        "packages/harness-core/pyproject.toml",
        "skills/manifest.json",
    ]:
        file = repo / marker
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("")
        git(repo, "add", "--", marker)
    git(repo, "commit", "-qm", "initial")
    git(repo, "switch", "-qc", "feature")
    term = "Synthetic" + "RestrictedTerm"
    cfg.leak_denylist.parent.mkdir(parents=True)
    cfg.leak_denylist.write_text(term + "\n")
    cfg.leak_denylist.chmod(0o600)
    values = {
        "clean": "safe",
        "address": "sample" + "@" + "dummy-corp.dev",
        "term": term,
        "secret": "AK" + "IA" + "98765432" + "10ABCDEF",
        "removed_later": term,
    }
    test = repo / "test_case.py"
    test.write_text(
        """import pytest
@pytest.fixture
def case():
    return """
        + repr(values[kind])
        + "\n"
    )
    git(repo, "add", "--", test.name)
    git(repo, "commit", "-qm", "add test")
    if kind == "removed_later":
        git(repo, "rm", "-q", "--", test.name)
        git(repo, "commit", "-qm", "remove test")
    git(repo, "switch", "-q", "main")
    monkeypatch.chdir(repo)
    expected = 0 if kind == "clean" else 3
    assert harness_cli.main(["leak", "scan", "--range", "main..feature"]) == expected
    assert harness_cli.main(["land", "feature", "--workspace", str(repo)]) == expected
    result = land.land_branch(
        cfg,
        repo,
        radar.current_actor(),
        "feature",
        apply=True,
        ruleset=leak.Ruleset.local(leak.Denylist.load(cfg.leak_denylist)),
    )
    assert result["ok"] == (expected == 0), result
    if expected:
        assert any(
            hit["path"] == test.name and hit["line"] == 4 for hit in result["leak_hits"]
        ), result
        assert values[kind] not in str(result["leak_hits"])
    else:
        assert result["applied"] and test.exists()
