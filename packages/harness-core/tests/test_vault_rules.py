"""Which project asks, however it is reached, and that no other one gets at what belongs to it. All values are invented."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from harness_core import actor, paths, vault, vault_origin, vault_rules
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
    # Git's own clean-up would go on in the background, while a test clones the folder.
    still = ["-c", "maintenance.auto=false", "-c", "gc.auto=0"]
    me = ["-c", "user.name=x", "-c", "user.email=x@example.org", *still]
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
    """A folder without Git and a repository without a commit say nothing of where they come from."""
    repository(tmp_path / "a/app", "of a")
    (tmp_path / "plain/app/docs").mkdir(parents=True)
    (tmp_path / "other/app").mkdir(parents=True)
    for name in ("new", "newer"):
        (tmp_path / name / "app").mkdir(parents=True)
        git(tmp_path / name / "app", "init", "-q")
    all_ = ("a/app", "plain/app", "other/app", "new/app", "newer/app")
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


def test_only_a_marked_folder_makes_one_project_of_what_lies_in_it(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many people have all their work in one folder, also that of several customers."""
    code = tmp_path / "code"
    acme, bolt = (repository(code / name, name) for name in ("acme", "bolt"))
    (code / "notes/old").mkdir(parents=True)
    of = {"of-acme": acme, "of-bolt": bolt, "of-code": code}
    for name, folder in of.items():
        monkeypatch.chdir(folder)
        vault.give(conf, name, kind="service-key", what="x", fields={"key": FIRST})

    def opens(folder: Path) -> list[str]:
        monkeypatch.chdir(folder)
        return [name for name in of if may_use(conf, name)]

    assert (opens(acme), opens(bolt), opens(code)) == (["of-acme"], ["of-bolt"], ["of-code"])  # fmt: skip
    # The folder of a thread with a checkout of each says no more about them.
    task = tmp_path / "task"
    for main in (acme, bolt):
        git(main, "worktree", "add", "-q", str(task / main.name))
    assert opens(code / "notes/old") == opens(task) == []
    assert opens(task / "acme") == ["of-acme"]
    # Somebody has said that they belong together.
    (code / ".harness.toml").write_text("")
    for folder in (acme, code, code / "notes/old"):
        assert opens(folder) == ["of-acme", "of-bolt", "of-code"], folder
    # And that says nothing about the folder in which it lies.
    assert opens(tmp_path) == []


def test_a_fork_of_the_same_template_is_another_project(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same name and the same first commit, and two customers."""
    base = repository(tmp_path / "base/app", "template")
    urls = {
        "a": "https://git.example.org/customer-a/app.git",
        "a2": "git@git.example.org:customer-a/app",
        "a3": "ssh://git@git.example.org:22/Customer-A/app.git/",
        "b": "https://git.example.org/customer-b/app.git",
        "c": "https://other.example.org/customer-a/app.git",
    }
    for name, url in urls.items():
        clone = ["git", "clone", "-q", str(base), str(tmp_path / name / "app")]
        subprocess.run(clone, check=True, timeout=20)
        git(tmp_path / name / "app", "remote", "set-url", "origin", url)
    monkeypatch.chdir(tmp_path / "a/app")
    key(conf)
    for name in urls:
        monkeypatch.chdir(tmp_path / name / "app")
        assert may_use(conf) == name.startswith("a"), name
    # A copy of the files alone, with its history begun anew, is another one too, and so is the template.
    monkeypatch.chdir(base)
    assert not may_use(conf)
    [row] = [one for one in vault.listing(conf).rows] or [None]
    assert row is None


def test_a_repository_of_which_nobody_knows_where_it_comes_from_opens_nothing_for_the_others(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two workspaces have one library in common. The other one of the second has no commit yet, or comes from a machine
    that is off."""
    lib = "https://git.example.org/team/lib.git"
    for name in ("shop", "bank", "both"):
        git(repository(tmp_path / name / "lib", "lib"), "remote", "add", "origin", lib)
        (tmp_path / name / "t3.json").write_text("{}")
    repository(tmp_path / "shop/front", "front")
    own = tmp_path / "bank/own"
    own.mkdir()
    git(own, "init", "-q")
    monkeypatch.chdir(tmp_path / "shop/front")
    key(conf)
    monkeypatch.chdir(tmp_path / "bank/own")
    assert not may_use(conf)
    vault.give(conf, "of-bank", kind="service-key", what="x", fields={"key": SECOND})
    monkeypatch.chdir(tmp_path / "shop/lib")
    assert not may_use(conf, "of-bank")
    monkeypatch.chdir(tmp_path / "both/lib")
    assert may_use(conf) and may_use(conf, "of-bank")
    # And what somebody has got in one of them is no copy for the other (`vault.copies`).
    monkeypatch.chdir(tmp_path / "bank/own")
    bank = vault_rules.known(vault.who(conf).project)
    monkeypatch.chdir(tmp_path / "both/lib")
    assert bank != vault_rules.known(vault.who(conf).project)


def test_what_comes_later_into_the_same_folder_is_another_project(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = repository(tmp_path / "template", "the first commit of all of them")
    app = tmp_path / "app"

    def clone(url: str) -> None:
        monkeypatch.chdir(tmp_path)
        shutil.rmtree(app, ignore_errors=True)
        make = ["git", "clone", "-q", str(template), str(app)]
        subprocess.run(make, check=True, timeout=20)
        git(app, "remote", "set-url", "origin", url)
        monkeypatch.chdir(app)

    clone("https://git.example.org/customer-a/app.git")
    key(conf)
    clone("https://git.example.org/customer-b/app.git")
    assert not may_use(conf)
    clone("https://git.example.org/customer-a/app.git")
    assert may_use(conf)
    # A repository that has really moved looks the same. So a person says it, there and once.
    clone("https://git.example.org/new-name/app.git")
    with refused("vault_other_project"):
        vault.sort(conf, "map", "map", projects=["."])
    monkeypatch.delenv("CLAUDECODE")
    vault.sort(conf, "map", "map", projects=["."])
    monkeypatch.setenv("CLAUDECODE", "1")
    assert may_use(conf)
    # Also where neither the old nor the new one comes from anywhere.
    monkeypatch.chdir(tmp_path)
    shutil.rmtree(app)
    monkeypatch.chdir(repository(app, "of a"))
    vault.give(conf, "alone", kind="service-key", what="x", fields={"key": FIRST})
    monkeypatch.chdir(tmp_path)
    shutil.rmtree(app)
    monkeypatch.chdir(repository(app, "of somebody else"))
    assert not may_use(conf, "alone")


def test_nothing_goes_from_a_project_to_its_fork_in_steps(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As people make a fork: the address gets another name, and then the new one is added."""
    base = repository(tmp_path / "base", "first")
    old, new = (f"https://git.example.org/{one}/app.git" for one in ("team", "fork"))
    for name, url in {"app": old, "other": old, "fork": new}.items():
        clone = ["git", "clone", "-q", str(base), str(tmp_path / name)]
        subprocess.run(clone, check=True, timeout=20)
        git(tmp_path / name, "remote", "set-url", "origin", url)

    def opens(name: str) -> bool:
        monkeypatch.chdir(tmp_path / name)
        return may_use(conf)

    monkeypatch.chdir(tmp_path / "app")
    key(conf)
    git(tmp_path / "app", "remote", "rename", "origin", "upstream")
    assert not opens("app") and opens("other")
    git(tmp_path / "app", "remote", "add", "origin", new)
    assert not opens("app") and not opens("fork") and opens("other")


def test_an_agent_does_not_give_it_to_all_who_share_a_library(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("shop/lib", "shop/front", "bank/lib", "bank/own"):
        url = f"https://git.example.org/team/{name.rpartition('/')[2]}.git"
        git(repository(tmp_path / name, name[-3:]), "remote", "add", "origin", url)
    for name in ("shop", "bank"):
        (tmp_path / name / "t3.json").write_text("{}")
    monkeypatch.chdir(tmp_path / "shop/front")
    key(conf)
    with refused("vault_loosened"):
        vault.sort(conf, "map", "map", projects=["lib"])
    vault.sort(conf, "map", "map", projects=["."])
    monkeypatch.chdir(tmp_path / "bank/own")
    assert not may_use(conf)
    # A person may.
    monkeypatch.delenv("CLAUDECODE")
    monkeypatch.chdir(tmp_path / "shop/front")
    vault.sort(conf, "map", "map", projects=["lib"])
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.chdir(tmp_path / "bank/own")
    assert may_use(conf)


def test_two_machines_with_the_same_folders_are_two(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many machines are called the same by themselves, and nobody has given these another name yet."""
    monkeypatch.chdir(repository(tmp_path / "app", "the same on both"))
    found: set[str] = set()
    for one in ("a", "b"):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / one))
        at = paths.resolve()
        at.ensure_config_dir(at.host_toml.parent)
        row = "ssh = 'x'\nfolder = '~/x'\npython = 'p'\nuv = 'u'\ncheckouts = []\n"
        at.host_toml.write_text("[machines.keeper]\n" + row)
        found.add(vault_rules.known(vault.who(at).project))
    assert len(found) == 2


def test_a_name_of_the_ssh_settings_is_the_host_that_it_stands_for(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ssh = tmp_path / "bin/ssh"
    ssh.parent.mkdir()
    ssh.write_text("#!/bin/sh\n[ $1 = -G ] && [ $3 = work ] && echo hostname git.example.org\n")  # fmt: skip
    ssh.chmod(0o700)
    monkeypatch.setenv("PATH", f"{ssh.parent}:/usr/bin:/bin")
    for name, url in {"a": "git@work:team/app.git", "b": "https://git.example.org/team/app"}.items():  # fmt: skip
        git(repository(tmp_path / name, "first"), "remote", "add", "origin", url)
    monkeypatch.chdir(tmp_path / "a")
    key(conf)
    monkeypatch.chdir(tmp_path / "b")
    assert may_use(conf)


_SETTINGS = """
Host work github.work git.example.org-work
  HostName git.example.org
Host github.com
  HostName ssh.github.com
  Port 443
Host first-shop.gate
  HostName gate.example.org
  Port 2201
Host second-shop.gate
  HostName gate.example.org
  Port 2202
Host org
  HostName git.example.org
Host first-shop
  HostName git.internal
  ProxyJump ann@bastion-a
Host second-shop
  HostName git.internal
  ProxyJump bob@bastion-b
Host third-shop
  HostName 127.0.0.1
  ProxyCommand tunnel third %h %p
"""


@pytest.mark.parametrize(
    ("url", "source"),
    [
        *((f"git@{host}:Team/App.git", "git.example.org/team/app") for host in ("work", "github.work", "git.example.org-work", "GitHub.Work", "org")),
        # Many reach a site at another address for ssh, and over https it is the same site.
        ("git@github.com:x/app.git", "github.com/x/app"),
        ("https://github.com/x/app", "github.com/x/app"),
        # Two servers behind one gate are two.
        ("git@first-shop.gate:app.git", "gate.example.org:2201/app"),
        ("git@second-shop.gate:app.git", "gate.example.org:2202/app"),
        ("ssh://git@gate.example.org:2201/app.git", "gate.example.org:2201/app"),
        ("ssh://git@gate.example.org:2202/app.git", "gate.example.org:2202/app"),
        ("ssh://git@first-shop.gate:22/app.git", "gate.example.org/app"),
        ("https://git.example.org:443/x/app", "git.example.org/x/app"),
        ("https://git.example.org:8443/x/app", "git.example.org:8443/x/app"),
        # One name in two nets are two servers too. Who signs in on the way says nothing.
        ("git@first-shop:app.git", "git.internal:way-39550d1c4b03/app"),
        ("git@second-shop:app.git", "git.internal:way-c2961bebd569/app"),
        ("git@third-shop:app.git", "127.0.0.1:way-4e7840c1ac07/app"),
        # The same address, written in another way.
        ("https://git.example.org/team/App.GIT", "git.example.org/team/app"),
        ("https://git.example.org/%7Eann/my%20app.git/", "git.example.org/%7Eann/my%20app"),
        ("ssh://git@git.example.org/~ann/my app", "git.example.org/%7Eann/my%20app"),
        ("https://git.example.org/a%2Fb", "git.example.org/a%252fb"),
        ("https://git.example.org/a%00b", "git.example.org/a%00b"),
        ("https://git.example.org/a%ffb", "git.example.org/a%FFb"),
    ],
)  # fmt: skip
def test_the_same_address_is_the_same_however_it_is_written(
    conf: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    source: str,
) -> None:
    program, real = tmp_path / "bin/ssh", shutil.which("ssh")
    if real is None:
        pytest.skip("this machine has no ssh")
    (tmp_path / "settings").write_text(_SETTINGS)
    program.parent.mkdir()
    program.write_text(f'#!/bin/sh\nexec {real} -F {tmp_path}/settings "$@"\n')
    program.chmod(0o700)
    monkeypatch.setenv("PATH", f"{program.parent}:/usr/bin:/bin")
    repo = repository(tmp_path / "x", "first")
    git(repo, "remote", "add", "origin", url)
    assert vault_origin.of(conf, repo)[1] == source


def test_a_folder_whose_address_is_written_with_numbers_is_found(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = repository(tmp_path / "my app", "first")
    monkeypatch.chdir(app)
    key(conf)
    url = "file://" + quote(str(app))
    copy = ["git", "clone", "-q", url, str(tmp_path / "copy")]
    subprocess.run(copy, check=True, timeout=20)
    for wrong in ("%00", "/nothing"):
        git(repository(tmp_path / f"x{wrong[1:]}", "x"), "remote", "add", "origin", url + wrong)  # fmt: skip
        monkeypatch.chdir(tmp_path / f"x{wrong[1:]}")
        assert not may_use(conf)
    monkeypatch.chdir(tmp_path / "copy")
    assert may_use(conf)


def test_a_clone_of_one_of_our_own_machines_is_what_that_one_is(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There it can have an address on the site where the project lies, or none."""
    ssh, there = tmp_path / "bin/ssh", tmp_path / "there"
    ssh.parent.mkdir()
    ssh.write_text(f"""#!/bin/sh
echo x >> {tmp_path}/trips
[ -e {tmp_path}/off ] && exit 255
for last; do :; done
cd {there} && HOME={there} exec /bin/sh -c "$last"
""")
    ssh.chmod(0o700)
    monkeypatch.setenv("PATH", f"{ssh.parent}:/usr/bin:/bin")
    conf.ensure_config_dir(conf.host_toml.parent)
    row = "folder = '~/x'\npython = 'p'\nuv = 'u'\ncheckouts = []\n"
    conf.host_toml.write_text(f"[machines.big]\nssh = 'me@big-1'\n{row}")
    url = "https://git.example.org/team/app.git"
    git(repository(there / "work/app", "of app"), "remote", "add", "origin", url)
    repository(there / "work/new", "of new")
    for name, remote, from_ in (
        ("whole", "origin", url),
        ("copy", "origin", "big:work/app"),
        ("other-name", "backup", f"me@big-1:{there}/work/app"),
        ("new", "origin", "big:work/new"),
        ("new-too", "origin", f"ssh://big-1{there}/work/new"),
        ("short", "backup", "the-big-one:app"),
    ):
        git(repository(tmp_path / name, name), "remote", "add", remote, from_)
    # Git can have a short way to write the beginning of an address.
    git(tmp_path / "short", "config", f"url.me@big-1:{there}/work/.insteadOf", "the-big-one:")  # fmt: skip
    monkeypatch.chdir(tmp_path / "whole")
    key(conf)
    monkeypatch.chdir(tmp_path / "new")
    vault.give(conf, "of-new", kind="service-key", what="x", fields={"key": SECOND})
    for name, has in (
        ("copy", [1, 0]),
        ("other-name", [1, 0]),
        ("short", [1, 0]),
        ("new-too", [0, 1]),
    ):
        monkeypatch.chdir(tmp_path / name)
        assert [may_use(conf), may_use(conf, "of-new")] == has, name
    # Each is asked once a day, and it stays what it is while that machine is off.
    trips = len((tmp_path / "trips").read_text().split())
    assert trips == 4
    (tmp_path / "off").touch()
    monkeypatch.chdir(tmp_path / "copy")
    assert may_use(conf) and len((tmp_path / "trips").read_text().split()) == trips
    # One that was never asked is only itself, and nobody waits for the machine at each use.
    git(repository(tmp_path / "late", "x"), "remote", "add", "origin", "big:work/late")
    monkeypatch.chdir(tmp_path / "late")
    assert not may_use(conf) and not may_use(conf, "of-new")
    assert len((tmp_path / "trips").read_text().split()) == trips + 1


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
    git(app, "remote", "add", "origin", "https://git.example.org/y/acme-app.git")
    assert not may_use(conf)


def test_a_clone_that_is_cut_short_is_the_same_project(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = repository(tmp_path / "app", "first")
    git(whole, "commit", "-q", "--allow-empty", "-m", "second")
    cut = ["git", "clone", "-q", "--depth", "1", f"file://{whole}", str(tmp_path / "x")]
    subprocess.run(cut, check=True, timeout=20)
    monkeypatch.chdir(tmp_path / "x")
    key(conf)
    monkeypatch.chdir(whole)
    assert may_use(conf)


def test_an_agent_cannot_open_it_to_every_project_of_a_name(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repository(tmp_path / "a/app", "of a"))
    for named in (["docs"], ["app", "docs"]):
        with refused("vault_loosened"):
            key(conf, projects=named)
    assert vault.entries(conf) == []
    # Its own it may name, and a person any other.
    key(conf)
    key(conf, SECOND, projects=["app"])
    monkeypatch.chdir(repository(tmp_path / "b/app", "of b"))
    assert not may_use(conf)
    monkeypatch.chdir(tmp_path / "a/app")
    monkeypatch.delenv("CLAUDECODE")
    key(conf, FIRST, projects=["app", "docs"])
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.chdir(repository(tmp_path / "docs", "of docs"))
    assert may_use(conf)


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
    monkeypatch.delenv("CLAUDECODE")
    key(conf, projects=["app", "docs"])
    monkeypatch.setenv("CLAUDECODE", "1")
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
