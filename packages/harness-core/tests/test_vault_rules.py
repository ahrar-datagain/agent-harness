"""Which project asks, however it is reached, and that no other one gets at what belongs to it. All values are invented."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from harness_core import actor, paths, radar, vault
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


def may_use(conf: paths.HarnessPaths, name: str = "map") -> bool:
    try:
        with vault.using(conf, name, what="look"):
            return True
    except HarnessError as exc:
        assert exc.code == "vault_other_project"
        return False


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
        assert may_use(conf), folder
    # Another one of the same name is another one.
    monkeypatch.chdir(repository(tmp_path / "b/app", "of b"))
    assert not may_use(conf)
    assert vault.listing(conf) == ([], 1, 0)


def test_a_name_alone_opens_nothing(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder without Git, a repository without a commit and one that is cut short have no first commit to go by."""
    whole = repository(tmp_path / "a/app", "of a")
    (tmp_path / "plain/app/docs").mkdir(parents=True)
    (tmp_path / "other/app").mkdir(parents=True)
    for name in ("new", "newer"):
        (tmp_path / name / "app").mkdir(parents=True)
        git(tmp_path / name / "app", "init", "-q")
    git(whole, "commit", "-q", "--allow-empty", "-m", "second")
    cut = ["git", "clone", "-q", "--depth", "1", f"file://{whole}", str(tmp_path / "cut/app")]  # fmt: skip
    subprocess.run(cut, check=True, timeout=20)
    all_ = ("a/app", "plain/app", "other/app", "new/app", "newer/app", "cut/app")
    for giver in all_:
        monkeypatch.chdir(tmp_path / giver)
        vault.give(conf, giver.replace("/", "-"), kind="service-key", what="x", fields={"key": FIRST})  # fmt: skip
    for asker in all_:
        monkeypatch.chdir(tmp_path / asker)
        found = [giver for giver in all_ if may_use(conf, giver.replace("/", "-"))]
        assert found == [asker]


def test_the_repositories_of_a_marked_workspace_are_one_project(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = [repository(tmp_path / "shop" / name, name) for name in ("back", "front")]
    monkeypatch.chdir(both[0])
    key(conf)
    monkeypatch.chdir(both[1])
    # That they lie side by side says nothing yet.
    assert not may_use(conf)
    (tmp_path / "shop/t3.json").write_text("{}")
    (tmp_path / "shop/docs/plans").mkdir(parents=True)
    monkeypatch.chdir(both[0] / "packages")
    vault.give(conf, "all", kind="service-key", what="x", fields={"key": SECOND})
    for folder in (both[1], tmp_path / "shop", tmp_path / "shop/docs/plans"):
        monkeypatch.chdir(folder)
        assert may_use(conf, "all") and may_use(conf), folder
    # On another machine one of them may lie alone, or beside others in a folder of another name.
    copy = ["git", "clone", "-q", str(both[0]), str(tmp_path / "far/shop-back")]
    subprocess.run(copy, check=True, timeout=20)
    monkeypatch.chdir(tmp_path / "far/shop-back")
    assert may_use(conf, "all")
    vault.give(conf, "alone", kind="service-key", what="x", fields={"key": FIRST})
    monkeypatch.chdir(both[1])
    assert may_use(conf, "alone")
    # A repository that two workspaces share opens neither of them to the other.
    monkeypatch.chdir(repository(tmp_path / "bank/own", "own"))
    subprocess.run(copy[:-1] + [str(tmp_path / "bank/back")], check=True, timeout=20)
    (tmp_path / "bank/t3.json").write_text("{}")
    assert not may_use(conf, "all")


def test_whoever_stands_in_the_folder_of_several_works_in_all_of_them(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Most of them have no mark, and T3 opens a thread in the folder itself."""
    shop = tmp_path / "shop"
    back, front = (repository(shop / name, name) for name in ("back", "front"))
    (shop / "notes/old").mkdir(parents=True)
    monkeypatch.chdir(back)
    vault.give(conf, "of-back", kind="service-key", what="x", fields={"key": FIRST})
    monkeypatch.chdir(shop)
    vault.give(conf, "of-all", kind="service-key", what="x", fields={"key": SECOND})
    [row, _] = vault.entries(conf)
    assert (row["name"], row["projects"]) == ("of-all", ["shop"])
    # Also in a folder of a thread, with a checkout of each.
    task = tmp_path / "task"
    for main in (back, front):
        git(main, "worktree", "add", "-q", str(task / main.name))
    for folder in (shop, shop / "notes/old", task):
        monkeypatch.chdir(folder)
        assert may_use(conf, "of-all") and may_use(conf, "of-back"), folder
    for folder in (front, task / "front"):
        monkeypatch.chdir(folder)
        assert may_use(conf, "of-all") and not may_use(conf, "of-back")
    # The folder in which all projects lie is none.
    monkeypatch.chdir(tmp_path)
    assert not may_use(conf, "of-all") and not may_use(conf, "of-back")


def test_what_is_given_before_the_first_commit_stays_usable(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.chdir(app)
    git(app, "init", "-q")
    for name in ("map", "mail"):
        vault.give(conf, name, kind="service-key", what="x", fields={"key": FIRST})
    git(app, "commit", "-q", "--allow-empty", "-m", "first")
    clone = ["git", "clone", "-q", str(app), str(tmp_path / "far/app")]
    subprocess.run(clone, check=True, timeout=20)
    monkeypatch.chdir(tmp_path / "far/app")
    assert not may_use(conf) and not may_use(conf, "mail")
    # The first use or new value from the folder itself says which project it is, and then every clone has it.
    monkeypatch.chdir(app)
    assert may_use(conf)
    vault.give(conf, "mail", fields={"key": SECOND})
    monkeypatch.chdir(tmp_path / "far/app")
    assert may_use(conf) and may_use(conf, "mail")


def test_a_project_keeps_what_it_has_when_it_changes_on_its_own_machine(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = tmp_path / "shop"
    back = repository(shop / "back", "back")
    repository(shop / "old", "old")
    (shop / "t3.json").write_text("{}")
    monkeypatch.chdir(back)
    vault.give(conf, "of-shop", kind="service-key", what="x", fields={"key": FIRST})
    shutil.rmtree(shop / "old")
    repository(shop / "new", "new")
    assert may_use(conf, "of-shop")
    # With nothing left of what it was, it is another project in the same place.
    shutil.rmtree(back)
    monkeypatch.chdir(shop / "new")
    assert not may_use(conf, "of-shop")
    # And a repository that gets the address from which it is cloned has another name from then on, for every clone.
    app = repository(tmp_path / "app", "of a")
    monkeypatch.chdir(app)
    key(conf)
    git(app, "remote", "add", "origin", "https://git.example.org/x/acme-app.git")
    assert may_use(conf)
    clone = ["git", "clone", "-q", str(app), str(tmp_path / "far")]
    subprocess.run(clone, check=True, timeout=20)
    monkeypatch.chdir(tmp_path / "far")
    git(tmp_path / "far", "remote", "set-url", "origin", "ssh://git.example.org/x/acme-app")  # fmt: skip
    assert may_use(conf)
    # Another repository in the same place is another project.
    shutil.rmtree(app)
    monkeypatch.chdir(repository(app, "of b"))
    git(app, "remote", "add", "origin", "https://git.example.org/x/acme-app.git")
    assert not may_use(conf)


def test_clones_that_are_cut_short_at_the_same_place_are_one(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = repository(tmp_path / "app", "first")
    git(whole, "commit", "-q", "--allow-empty", "-m", "second")
    for n, of in enumerate((whole, whole)):
        cut = ["git", "clone", "-q", "--depth", "1", f"file://{of}", str(tmp_path / f"{n}/x")]  # fmt: skip
        subprocess.run(cut, check=True, timeout=20)
    monkeypatch.chdir(tmp_path / "0/x")
    key(conf)
    monkeypatch.chdir(tmp_path / "1/x")
    assert may_use(conf)
    monkeypatch.chdir(whole)
    assert not may_use(conf)


def test_repositories_right_in_a_folder_of_the_system_are_no_project() -> None:
    assert not radar.works_as_one(Path("/tmp"), Path("/nowhere"))
    assert not radar.works_as_one(Path("/srv"), Path("/nowhere"))


def test_a_home_that_is_kept_in_git_makes_no_project_of_all_that_is_in_it(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = repository(tmp_path / "home", "settings")
    app, other = (repository(home / name, name) for name in ("app", "other"))
    monkeypatch.chdir(app)
    key(conf)
    for folder in (other, home, home / "packages"):
        monkeypatch.chdir(folder)
        assert not may_use(conf), folder


def test_two_machines_that_call_themselves_the_same_are_two(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alone = vault.who(conf).machine
    assert alone == os.uname().nodename
    names: set[str] = set()
    for one in ("a", "b"):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / one))
        at = paths.resolve()
        at.ensure_config_dir(at.host_toml.parent)
        row = "ssh = 'x'\nfolder = '~/x'\npython = 'p'\nuv = 'u'\ncheckouts = []\n"
        at.host_toml.write_text("[machines.keeper]\n" + row)
        names.add(vault.who(at).machine)
    assert len(names) == 2 and all(one.startswith(alone + "-") for one in names)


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
    monkeypatch.chdir(repository(tmp_path / "app", "of a"))
    key(conf, projects=["app", "docs"])
    [row] = vault.entries(conf)
    assert row["projects"] == ["app", "docs"]
    # The one where it was given is exact. Of the other only the name is known.
    monkeypatch.chdir(repository(tmp_path / "docs", "of docs"))
    assert may_use(conf)
    monkeypatch.chdir(repository(tmp_path / "b/app", "of b"))
    assert not may_use(conf)
    # A person who changes something else means the same projects as before.
    monkeypatch.delenv("CLAUDECODE")
    key(conf, SECOND, projects=["app"])
    monkeypatch.setenv("CLAUDECODE", "1")
    assert not may_use(conf)
    monkeypatch.chdir(tmp_path / "docs")
    assert not may_use(conf)
    monkeypatch.chdir(tmp_path / "app")
    assert may_use(conf)
