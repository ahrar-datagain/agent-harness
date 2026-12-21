"""The landing decision must scan Git objects using the same baseline as the range CLI."""

import subprocess
from pathlib import Path

import pytest

import harness_cli
from harness_core import land, leak, paths, radar

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


def git(repo: Path, *args: str, data: str | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=data,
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


def test_range_review_uses_one_snapshot_and_batched_git(tmp_path: Path) -> None:
    import sqlite3
    import tomllib
    from unittest.mock import patch

    from harness_core.leak.repository import Repository
    from harness_core.leak.review import WorkspaceScan

    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "dev@example.org")
    git(repo, "commit", "-qm", "base", "--allow-empty")
    cfg = paths.resolve()
    cfg.leak_denylist.parent.mkdir(parents=True)
    cfg.leak_denylist.write_text("Exampleliteral\n")
    (repo / ".harness.toml").write_text('[leak]\nprivate_names="allow"\n')
    source = Repository.at(repo)
    blob = git(repo, "hash-object", "-w", "--stdin", data="Exampleliteral\n")
    calls: list[int] = []
    for count in (1, 1000):
        tree = git(
            repo,
            "mktree",
            data="".join(f"100644 blob {blob}\tfile-{i}.txt\n" for i in range(count)),
        )
        tip = git(repo, "commit-tree", tree, "-p", "main", "-m", "change")
        scan = WorkspaceScan(cfg)
        with (
            patch.object(tomllib, "load", wraps=tomllib.load) as policy,
            patch.object(leak.Denylist, "load", wraps=leak.Denylist.load) as private,
            patch.object(sqlite3, "connect", side_effect=AssertionError) as sql,
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as external,
        ):
            assert not scan.range_hits(source, f"main..{tip}")
            assert scan.allowed_matches == count
            assert policy.call_count == private.call_count == 1
            assert sql.call_count == 0
            calls.append(external.call_count)
    print("Git calls at 1 and 1,000 paths", calls)
    assert 0 < calls[0] == calls[1]


def test_landing_reuses_deployment_preflight_for_range_and_gate(tmp_path: Path) -> None:
    from unittest.mock import patch

    from harness_core import ui_proof

    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "dev@example.org")
    (repo / ".harness.toml").write_text(
        '[land.environments.stage]\nbase_url="https://stage.example.org"\n'
        'require_deployed_on=["origin/main"]\n'
    )
    git(repo, "add", "--", ".harness.toml")
    git(repo, "commit", "-qm", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-qc", "candidate")
    (repo / "note.txt").write_text("ordinary")
    git(repo, "add", "--", "note.txt")
    git(repo, "commit", "-qm", "candidate")
    git(repo, "switch", "-q", "main")
    with patch.object(
        ui_proof, "validate_deployment_lines", wraps=ui_proof.validate_deployment_lines
    ) as check:
        result = land.land_branch(
            paths.resolve(), repo, radar.current_actor(), "candidate"
        )
        assert result["ok"], result
        assert check.call_count == 1
        assert harness_cli.main(["land", "candidate", "--workspace", str(repo)]) == 0
        assert check.call_count == 2
