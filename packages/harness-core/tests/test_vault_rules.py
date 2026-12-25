"""Which project asks, however it is reached, and that no other one gets at what belongs to it. All values are invented."""

import subprocess
from pathlib import Path
from typing import Any

import pytest

from harness_core import actor, paths, vault, vault_rules
from harness_core.errors import HarnessError

FIRST, SECOND = "First-Invented-1", "Second-Invented-2"


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for key in actor.AGENT_ENVIRONMENT:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    return paths.resolve()


def git(at: Path, *args: str) -> None:
    me = ["-c", "user.name=x", "-c", "user.email=x@example.org"]
    subprocess.run(["git", *me, "-C", str(at), *args], check=True, timeout=20)


def repository(at: Path, first: str) -> Path:
    (at / "packages/api").mkdir(parents=True)
    git(at, "init", "-q")
    git(at, "commit", "-q", "--allow-empty", "-m", first)
    return at


def key(conf: paths.HarnessPaths, value: str = FIRST, **more: Any) -> None:
    said: dict[str, Any] = {"kind": "service-key", "what": "maps"}
    vault.give(conf, "map", fields={"key": value}, **said | more)


def refused(code: str) -> Any:
    return pytest.raises(HarnessError, match=rf"error code={code}\b")


def test_a_project_is_the_same_in_every_folder_clone_and_worktree(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = repository(tmp_path / "a/app", "of a")
    git(app, "worktree", "add", "-q", str(tmp_path / "elsewhere"))
    subprocess.run(["git", "clone", "-q", str(app), str(tmp_path / "copy")], check=True, timeout=20)  # fmt: skip
    monkeypatch.chdir(app / "packages/api")
    key(conf)
    for folder in (app, tmp_path / "elsewhere", tmp_path / "copy"):
        monkeypatch.chdir(folder)
        with vault.using(conf, "map", what="look") as entry:
            assert entry.fields["key"] == FIRST
    # Another one of the same name is another one.
    monkeypatch.chdir(repository(tmp_path / "b/app", "of b"))
    with refused("vault_other_project"), vault.using(conf, "map", what="look"):
        pass
    assert vault.listing(conf) == ([], 1, 0)


def test_the_repositories_of_a_marked_workspace_are_one_project(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = [repository(tmp_path / "shop" / name, name) for name in ("back", "front")]
    monkeypatch.chdir(both[0])
    key(conf)
    monkeypatch.chdir(both[1])
    # That they lie side by side says nothing yet.
    with refused("vault_other_project"), vault.using(conf, "map", what="look"):
        pass
    (tmp_path / "shop/t3.json").write_text("{}")
    monkeypatch.chdir(both[0] / "packages")
    vault.give(conf, "all", kind="service-key", what="x", fields={"key": SECOND})
    for folder in (both[1], tmp_path / "shop"):
        monkeypatch.chdir(folder)
        with vault.using(conf, "all", what="look") as entry:
            assert entry.fields["key"] == SECOND


def test_no_other_project_changes_what_belongs_to_one(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repository(tmp_path / "a", "of a"))
    key(conf)
    key(conf, SECOND)
    monkeypatch.chdir(repository(tmp_path / "b", "of b"))
    with refused("vault_name_taken"):
        key(conf, "Third-Invented-3")
    with refused("vault_other_project"):
        vault.back(conf, "map")
    with refused("vault_other_project"):
        vault.take_out(conf, "map")
    vault.give(conf, "own", kind="service-key", what="x", fields={"key": FIRST})
    with refused("vault_name_taken"):
        vault.sort(conf, "own", "map")
    # A person at a terminal may, from everywhere.
    monkeypatch.delenv("CLAUDECODE")
    assert [row["name"] for row in vault.entries(conf)] == ["map", "own"]
    vault.back(conf, "map")
    monkeypatch.chdir(tmp_path / "a")
    with vault.using(conf, "map", what="look") as entry:
        assert entry.fields["key"] == FIRST
    monkeypatch.chdir(tmp_path / "b")
    vault.take_out(conf, "map")
    assert [row["name"] for row in vault.entries(conf)] == ["own"]


def test_a_person_names_a_project_by_its_plain_name(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = repository(tmp_path / "app", "of a")
    monkeypatch.chdir(app)
    key(conf, projects=["app", "docs"])
    [row] = vault.entries(conf)
    assert row["projects"] == ["app", "docs"]
    # What it is stays exact for the project that gave it, and a name alone fits every repository of that name.
    assert vault_rules.fits("app", vault_rules.project(conf))
    monkeypatch.chdir(repository(tmp_path / "docs", "of docs"))
    with vault.using(conf, "map", what="look"):
        pass
    monkeypatch.chdir(repository(tmp_path / "b/app", "of b"))
    with refused("vault_other_project"), vault.using(conf, "map", what="look"):
        pass
