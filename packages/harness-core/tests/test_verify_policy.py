from pathlib import Path

import pytest

from harness_core import paths, radar, verify, verify_policy
from harness_core.errors import HarnessError


def test_mapped_suite_and_direct_test_run_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "workspace"
    root.mkdir()
    (root / ".harness.toml").write_text(
        '[verify.mappings]\n"service.py" = ["test_shared.py", "test_contract.py"]\n'
        '"worker.py" = ["test_contract.py"]\n'
    )
    for name in ("service.py", "worker.py"):
        (root / name).write_text("value = 1\n")
    for name in ("test_shared.py", "test_contract.py"):
        (root / name).write_text("def test_case():\n    pass\n")
    import sys

    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / "pytest.ini").write_text("[pytest]\n")
    report = verify.verify_changed(
        paths.resolve(),
        root,
        radar.current_actor(),
        ["worker.py", "service.py", "test_shared.py"],
    )
    assert report["status"] == "passed", report
    command = report["steps"][-1]["command"]
    assert command.count("test_contract.py") == command.count("test_shared.py") == 1
    assert "2 passed" in report["steps"][-1]["output"]


@pytest.mark.parametrize(
    "target", ["", ".", "..", "/a.py", "../other.py", "a/../b.py", "dir/", "test_*"]
)
def test_mapping_rejects_nonliteral_paths(target: str) -> None:
    with pytest.raises(HarnessError, match="workspace_policy_invalid"):
        verify_policy.validate_verify({"mappings": {"example.py": [target]}})


def test_mapped_sources_stay_in_their_repository(tmp_path: Path) -> None:
    repo = tmp_path / "source"
    repo.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (repo / "changes.py").write_text("")
    (other / "test_external.py").write_text("")
    external = repo / "test_link.py"
    external.symlink_to(other / "test_external.py")
    for path in (
        "other/test_external.py",
        "source/test_link.py",
        "source/test_missing.py",
    ):
        policy = verify_policy.validate_verify(
            {"mappings": {"source/changes.py": [path]}}
        )
        with pytest.raises(HarnessError, match="workspace_policy_invalid"):
            verify.select_tests(tmp_path, repo, ["changes.py"], policy)


def test_current_workspace_mapping_covers_shared_suites() -> None:
    import tomllib

    root = Path(__file__).resolve().parents[3]
    declaration = tomllib.loads((root / ".harness.toml").read_text())["verify"]
    policy = verify_policy.validate_verify(declaration)
    paths = [
        f"packages/harness-core/src/harness_core/{module}.py"
        for module in ("work", "receipts", "land", "consult")
    ]
    selection = verify.select_tests(root, root, paths, policy)
    assert selection.untested == []
    assert {
        "tests/test_harness_v2.py",
        "tests/test_harness_v3.py",
        "tests/test_harness_v33.py",
        "tests/test_review_independence.py",
        "tests/test_parity.py",
        "tests/test_landing_environments.py",
    } <= set(selection.python)


def test_owner_scope_rejects_sibling_paths(tmp_path: Path) -> None:
    repo = tmp_path / "api"
    repo.mkdir()
    raw = verify_policy.validate_verify(
        {"mappings": {"api/a.py": ["api-other/test_a.py"]}}
    )
    with pytest.raises(HarnessError, match="workspace_policy_invalid"):
        verify_policy.for_workspace(raw, repo, tmp_path)


def test_scoped_mapping_and_advice_keep_the_owners_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import unmapped

    monkeypatch.setenv("HOME", str(tmp_path))
    group = tmp_path / "group"
    repo = group / "api"
    repo.mkdir(parents=True)
    (repo / "service.py").touch()
    (repo / "contract.py").write_text("def test_contract(): pass\n")
    (repo / "test_extra.py").write_text("import service\n")
    raw = verify_policy.validate_verify(
        {
            "mappings": {
                "api/service.py": ["api/contract.py"],
                "api-other/service.py": ["api-other/unrelated.py"],
            },
            "commands": {
                ".": {"pytest": ["pytest", "-s"]},
                "api": {"pytest": ["pytest", "-q"]},
            },
        }
    )
    policy = verify_policy.for_workspace(raw, repo, group)
    assert policy.commands == {".": {"pytest": ("pytest", "-q")}}
    assert policy.mappings == {"service.py": ("contract.py",)}
    assert verify.select_tests(repo, repo, ["service.py"], policy).python == [
        "contract.py"
    ]
    result = unmapped.import_gaps(
        paths.resolve(), repo, {repo: ["service.py"]}, {}, policy
    )
    assert (
        result["sources"]["service.py"]["mapping"]
        == '"api/service.py" = ["api/contract.py", "api/test_extra.py"]'
    )


def test_every_repository_test_has_a_source_trigger_or_an_explicit_reason() -> None:
    """Discover the same tree in a checkout and in a release export."""
    import tomllib

    from harness_core import unmapped

    root = Path(__file__).resolve().parents[3]
    policy = verify_policy.validate_verify(
        tomllib.loads((root / ".harness.toml").read_text())["verify"]
    )
    files: set[str] = set()
    for folder, dirs, names in root.walk():
        dirs[:] = [
            name
            for name in dirs
            if name
            not in {
                ".git",
                ".venv",
                "venv",
                "node_modules",
                "__pycache__",
                "build",
                "dist",
                ".tox",
                ".nox",
            }
        ]
        files.update((folder / name).relative_to(root).as_posix() for name in names)
    tests = {name for name in files if verify.is_test_file(Path(name))}
    declared = unmapped.declared_tests(policy)
    sources = {name for name in files if unmapped.is_source(Path(name), declared)}
    # Non-code owners (the workflow, for instance) can select tests too.
    assert not (policy.mappings.keys() - files)
    assert not (policy.mappings.keys() & tests)
    selected = verify.select_tests(
        root, root, sorted(sources | policy.mappings.keys()), policy, inventory=files
    )
    whole_suite_only = {
        "packages/host/tests/test_accounts_grep.py": "Checks every package for attempts to parse a human-readable table. No one module owns that rule.",
    }
    assert tests.difference(selected.python, selected.node) == set(whole_suite_only)
