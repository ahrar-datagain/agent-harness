"""Which project asks, however it is reached, and that no other one gets at what belongs to it. All values are invented."""

import base64
import hmac
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import pytest

from harness_cli import always
from harness_cli import main as harness
from harness_core import (
    actor,
    creds,
    paths,
    sign_in,
    vault,
    vault_ask,
    vault_origin,
    vault_over,
    vault_rules,
    vault_server,
)
from harness_core.errors import HarnessError

FIRST, SECOND = "First-Invented-1", "Second-Invented-2"
VALUE = "Kite-Invented-77"
AT = "2026-12-25T04:00:00.000Z"
SHOP = "https://shop.example/login"
RUNNER = Path(sign_in.__file__).with_name("_sign_in.cjs")


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, the_vault: Any) -> paths.HarnessPaths:  # fmt: skip
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for key in actor.AGENT_ENVIRONMENT:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    conf = paths.resolve()
    the_vault.let_in(conf)
    return conf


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


def test_a_project_is_the_same_in_every_folder_clone_and_worktree(conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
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
    assert vault.listing(conf) == ([], 1, [])


def test_a_name_alone_opens_nothing(conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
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


def test_the_repositories_of_a_marked_workspace_are_one_project(conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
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


def test_a_value_whose_lines_come_with_pauses_is_masked(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str]
) -> None:
    token = "".join(f"Tok{n:02}en-" for n in range(24))
    vault.give(conf, "long", kind="service-key", what="x", fields={"key": token})
    code = "import os, sys; v = os.environ['X']; " + (
        "import base64, time\n"
        "print('begin', flush=True)\n"
        "for line in base64.encodebytes(v.encode()).decode().splitlines():\n"
        "    print(line, flush=True); time.sleep(0.5)\n"
        "print('end')"
    )
    vault.run(conf, "long", [sys.executable, "-c", code], [vault.Place("X")], limit=20)
    said = capfd.readouterr().out
    wide = base64.b64encode(token.encode()).decode()
    assert not any(wide[n : n + 12] in said for n in range(len(wide) - 12))
    assert said.startswith("begin\n[vault value removed]\n") and said.endswith("\nend\n")  # fmt: skip


# ---- A value in a file is there as long as its command runs, however that ends ------------------------------------------

FILED = "File-Invented-661!"
WAITS = "import os, time; print(os.environ['F'], flush=True); time.sleep(60)"


@pytest.fixture
def filed(conf: paths.HarnessPaths) -> paths.HarnessPaths:
    key(conf, FILED)
    creds.put(conf, "old", scope="s", label="l", secret_bytes=FILED.encode(), backend="openssl-sealed")  # fmt: skip
    return conf


def started(*ours: str) -> tuple[subprocess.Popen[str], Path]:
    """Our command, and the file that the program below it has got."""
    code = "import sys; from harness_cli import main; sys.exit(main(sys.argv[1:]))"
    call = [sys.executable, "-B", "-c", code, *ours, "--", sys.executable, "-c", WAITS]
    env = os.environ | {"PYTHONPATH": ":".join(p for p in sys.path if p)}
    process = subprocess.Popen(call, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)  # fmt: skip
    assert process.stdout
    file = Path(process.stdout.readline().strip())
    assert file.read_text() == FILED and file.stat().st_mode & 0o077 == 0
    return process, file


def ends(what: str, file: Path) -> None:
    until = time.monotonic() + 5
    while file.exists():
        assert time.monotonic() < until, what
        time.sleep(0.02)


VAULT = ("vault", "run", "map", "--file", "F=key")
CREDS = ("creds", "exec", "old", "--file-env", "F")


@pytest.mark.parametrize("ours", [VAULT, CREDS], ids=["vault", "creds"])
@pytest.mark.parametrize("sign", ["SIGTERM", "SIGKILL"])
def test_the_file_is_gone_however_we_are_ended(filed: paths.HarnessPaths, ours: tuple[str, ...], sign: str) -> None:  # fmt: skip
    process, file = started(*ours)
    process.send_signal(getattr(signal, sign))
    process.wait(10)
    ends(sign, file)
    assert process.stdout
    process.stdout.close()


def test_what_a_power_cut_leaves_goes_and_what_is_in_use_stays(filed: paths.HarnessPaths) -> None:  # fmt: skip
    process, file = started(*VAULT)
    left = file.with_name(".cred-left")
    left.write_text(FILED)
    fresh = file.with_name(".cred-fresh")
    fresh.write_text(FILED)
    for one in (file, left):
        os.utime(one, (time.time() - 3600, time.time() - 3600))
    vault.entries(filed)
    assert (file.exists(), left.exists(), fresh.exists()) == (True, False, True)
    process.terminate()
    process.wait(10)
    assert process.stdout
    process.stdout.close()


def test_the_server_of_the_vault_says_who_has_read_a_value_and_what_has_changed(tmp_path: Path) -> None:  # fmt: skip
    def line(does: str, path: str, at: str, said: dict[str, str], **more: object) -> str:  # fmt: skip
        head = {"x-harness-who": [urlencode(said)]} if said else {}
        asked = {"operation": does, "path": path, "headers": head}
        who = {"display_name": "approle", "metadata": {"role_name": "big"}}
        row = {"time": at, "type": "response", "auth": who, "request": asked, **more}
        return json.dumps(row, separators=(",", ":")) + "\n"

    use = {"agent": "claude", "thread": "t 1", "project": "a&b#1", "for": "./test --in"}
    look, entry = {**use, "for": "said: list"}, "vault/data/open/shop-admin"
    log = tmp_path / "audit.log"
    log.with_name("audit.log.1").write_text(line("read", entry, "2026-12-25T12:00:00.5Z", use))  # fmt: skip
    log.write_text(
        line("read", entry, "2026-12-25T12:00:01.123456789Z", use)
        + line("read", entry, "2026-12-25T12:00:02Z", look)
        + line("read", entry, "2026-12-25T12:00:03Z", use, error="permission denied")
        + line("read", entry, "2026-12-25T12:00:03.5Z", use, response={"error": "x"})
        + line("read", "vault/data/open/_out", "2026-12-25T12:00:03.6Z", look)
        + line("list", "vault/detailed-metadata/open/", "2026-12-25T12:00:04Z", look)
        + line("update", "vault/data/log/uses", "2026-12-25T12:00:05Z", {})
        + line("update", "auth/approle/login", "2026-12-25T12:00:06Z", {})
        # Whoever isn't signed in makes lines of any form, and none of them stops the list.
        + json.dumps(
            {
                "time": "2026-12-25T12:00:06.5Z",
                "type": "response",
                "request": {"operation": "read"},
            }
        )
        + "\n"  # fmt: skip
        + '[]\n7\nnull\n{"type":"response","time":7}\n{"type":"response","request":null}\n'
        + '{"time":"2026-12-25T12:00:07Z","type":"response","auth"'
    )
    since = vault_server.time_of("2026-12-25T12:00:00Z")
    found, changed, until = vault_server._read(log, since)  # pyright: ignore[reportPrivateUsage]
    # A field can be called "error", and that somebody only looks at it is what they say themselves.
    assert [round(one.pop("at") - since, 3) for one in found] == [0.5, 1.123, 2, 3.5]
    assert found == [{"name": "shop-admin", "machine": "big", **one} for one in (use, use, look, use)]  # fmt: skip
    assert not changed and until == since + 6
    with log.open("a") as more:
        more.write("\n" + line("patch", entry, "2026-12-25T12:00:08Z", look))
    assert vault_server._read(log, until) == ([], True, since + 8)  # pyright: ignore[reportPrivateUsage]


def test_a_new_vault_never_takes_the_place_of_a_key_that_opens_copies() -> None:
    def said(ours: str, back: bool = False, copies: str = "b", key: str = "c", **lying: Any) -> str:  # fmt: skip
        there = {one: vault_server.Lies("", None, []) for one in "abc"}
        for name, (hash_, copied) in lying.items():
            there[name] = vault_server.Lies(hash_, None, ["1.snap"] * copied)
        try:
            vault_server.may_go_on(ours, back, copies, key, there)
        except HarnessError as exc:
            return exc.code.removeprefix("vault_server_")
        return "goes on"

    # New, the same again, and back. The key may be missing there, and may have lain on another machine until now.
    assert said("") == said("k") == said("k", c=("k", 0), b=("", 1)) == "goes on"
    assert said("", True, b=("", 1), c=("k", 0)) == said("k", a=("k", 0)) == "goes on"
    # The vault is gone, or this is another machine, and somebody runs it as always, with the names or without.
    assert said("", c=("k", 0)) == said("", b=("", 1)) == said("", copies="", key="", a=("k", 0)) == "elsewhere"  # fmt: skip
    assert said("k", c=("other", 0)) == "other_key"
    assert said("k", c=("k", 1)) == said("k", b=("other", 1)) == "together"
    assert said("", True, b=("k", 1), c=("k", 1)) == "together"
    assert said("", True, b=("", 1)) == said("", True, c=("k", 0)) == "nothing_there"
    assert said("k", True, b=("", 1), c=("k", 0)) == "is_there"
    # The copies were moved once, from b to a, and the ones on b are older.
    key = vault_server.Lies("k", None, [], (2, "x"))
    old, new = (vault_server.Lies("", None, ["1.snap"], (n, "x")) for n in (1, 2))
    vault_server.may_go_on("", True, "a", "c", {"a": new, "b": old, "c": key})
    for where in ({"a": new, "b": old, "c": key}, {"a": None, "b": old, "c": key}):
        with pytest.raises(HarnessError, match="newer_copies"):
            vault_server.may_go_on("", True, "b", "c", where)


# ---- What was given before there was a server ------------------------------------------------------------------------


def _sealed(conf: paths.HarnessPaths, box: str, values: dict[str, dict[str, Any]]) -> None:  # fmt: skip
    """As the store of before kept them."""
    key = conf.keys_dir / "vault.key"
    if not key.exists():
        key.write_bytes(bytes(range(32)))
    with closing(sqlite3.connect(conf.state / f"vault/{box}.sqlite3")) as db:
        db.execute("CREATE TABLE sealed(id TEXT PRIMARY KEY, data BLOB NOT NULL) STRICT")  # fmt: skip
        for id_, value in values.items():
            seal, mark = (hmac.digest(key.read_bytes(), f"{one} {id_}".encode(), "sha256") for one in ("seal", "mark"))  # fmt: skip
            call = ["openssl", "enc", "-aes-256-cbc", "-md", "sha256", "-pass", f"pass:{seal.hex()}"]  # fmt: skip
            body = subprocess.run(call, input=json.dumps(value).encode(), capture_output=True, check=True).stdout  # fmt: skip
            db.execute("INSERT INTO sealed VALUES(?, ?)", (id_, hmac.digest(mark, body, "sha256") + body))  # fmt: skip
        db.commit()


def test_what_was_given_before_there_was_a_server_comes_over_once(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:  # fmt: skip
    conf.ensure_state_dir(conf.state / "vault")
    now, project = int(time.time()), vault.who(conf).project
    ids = {n: f"{now:010x}{str(n) * 24}" for n in range(1, 6)}
    older, newer, broken, lost, typed_ = (ids[n] for n in range(1, 6))
    login = {"user": "ann", "password": FIRST}
    _sealed(conf, "values", {older: login, newer: login | {"password": VALUE}, broken: {"key": "Refused-1"}})  # fmt: skip
    waits: dict[str, Any] = {"label": "Mail key", "what": "x", "chat": True, "page": "", "fields": {"value": "Waited-Invented-3"}, "shown": []}  # fmt: skip
    _sealed(conf, "copies", {typed_: waits})
    file = conf.state / "vault/vault.sqlite3"
    with closing(sqlite3.connect(file)) as db:
        db.execute("CREATE TABLE entries(name, kind, what, projects, n)")
        db.execute("CREATE TABLE given(name, n, id, page, fields, mark, at, agent, thread, machine, chat, broken_at, until)")  # fmt: skip
        for name, kind in (("shop", "test-account"), ("bad", "service-key"), ("gone", "service-key")):  # fmt: skip
            db.execute("INSERT INTO entries VALUES(?, ?, 'x', ?, 1)", (name, kind, json.dumps([project])))  # fmt: skip
        fields, key = '{"password": true, "user": false}', '{"key": true}'
        for n, name, id_, shape, page, bad, until in ((1, "shop", older, fields, SHOP, 0, now + 900), (2, "shop", newer, fields, SHOP, 0, 0), (1, "bad", broken, key, "", now, 0), (1, "gone", lost, key, "", 0, 0)):  # fmt: skip
            db.execute("INSERT INTO given VALUES(?, ?, ?, ?, ?, '', 7, 'claude', 't', 'one', 0, ?, ?)", (name, n, id_, page, shape, bad, until))  # fmt: skip
        db.commit()
    with vault._here(conf) as db:  # pyright: ignore[reportPrivateUsage]
        db.execute("CREATE TABLE later(id INTEGER PRIMARY KEY, what TEXT, row TEXT)")
        row = json.dumps([typed_, ["claude", "beta", "one", project], AT])
        db.execute("INSERT INTO later(what, row) VALUES('take', ?)", (row,))
    # Each installation does it by itself, and says what is in the way.
    signs_in, bring = vault_rules.sign_in_file(conf), vault_over.bring
    away = signs_in.rename(conf.state / "away")
    with pytest.raises(HarnessError, match="vault_nowhere"):
        always._given(conf)  # pyright: ignore[reportPrivateUsage]
    away.rename(signs_in)
    with pytest.raises(HarnessError, match="vault_not_opened"):
        always._given(conf)  # pyright: ignore[reportPrivateUsage]
    # One can't be opened any more. It is named, and as long as it is nothing is taken away.
    assert harness(["vault", "come-over"]) == 3
    said = capfd.readouterr().out
    assert "2 entries of this machine and 1 typed here" in said and "gone can't be opened" in said  # fmt: skip
    assert f"Once that is given anew, delete them yourself: {conf.state}" in said
    assert harness(["vault"]) == 0
    assert "lies in the store of before" in capfd.readouterr().out
    assert harness(["vault", "come-over", "--then-delete"]) == 3 and file.exists()
    all_ = {row["name"]: row["broken"] for row in vault.entries(conf)}
    assert all_ == {"shop": False, "bad": True, "mail-key": False}
    assert vault.typed_names(conf, [("beta", AT)]) == {("beta", AT): ["mail-key"]}
    for password in (VALUE, FIRST):
        with vault.using(conf, "shop", what="look") as entry:
            assert entry.fields == {"user": "ann", "password": password}
            assert entry.pages == (SHOP,)
        vault.back(conf, "shop")
    # What somebody takes out there does not come back with the next time.
    vault.take_out(conf, "bad")
    # But the server can have come back from an older copy. Then what is missing comes once more, and nothing goes here.
    with vault_ask.Server(conf, vault.who(conf)) as v:
        v.gone("shop")
    with closing(sqlite3.connect(file)) as db:
        db.execute("DELETE FROM entries WHERE name = 'gone'")
        db.commit()
    assert harness(["vault", "come-over", "--then-delete"]) == 3 and file.exists()
    assert "Came over just now: shop." in capfd.readouterr().out
    # An older hook writes something in the middle of it.
    with closing(sqlite3.connect(file)) as db, monkeypatch.context() as patch:
        late: Callable[[Any], Any] = lambda _: (bring(conf), db.executescript("UPDATE given SET at = 8"))[0]  # fmt: skip  # noqa: E731
        patch.setattr(vault_over, "bring", late)
        assert harness(["vault", "come-over", "--then-delete"]) == 3 and file.exists()
    assert harness(["vault", "come-over", "--then-delete"]) == 0
    assert "Nothing of a value lies on this machine" in capfd.readouterr().out
    assert sorted(row["name"] for row in vault.entries(conf)) == ["mail-key", "shop"]
    assert [one.name for one in (conf.state / "vault").iterdir()] == ["here.sqlite3"]
    # Where nothing lies, no server is asked.
    signs_in.unlink()
    always._given(conf)  # pyright: ignore[reportPrivateUsage]


# ---- Where a password may be typed and sent ---------------------------------------------------------------------------


def test_a_page_can_not_choose_what_the_person_runs() -> None:
    for kind in ("other_address", "asks_elsewhere"):
        text = sign_in.say(sign_in.Answer("shop", kind, to="https://sts.example"))
        assert "\n  harness vault page shop https://sts.example\n" in f"{text}\n"
        for to in ("null", "http://shop.example", "https://x$(id);y.example"):
            nowhere = sign_in.say(sign_in.Answer("shop", kind, to=to))
            assert "harness vault" not in nowhere and "can't be added" in nowhere


@pytest.fixture(scope="module")
def node() -> str:
    found = shutil.which("node")
    if not found:
        pytest.skip("Node.js is not here")
    return found


@pytest.fixture
def js(node: str) -> Callable[[str], Any]:
    def run(code: str) -> Any:
        whole = f"const m = require({json.dumps(str(RUNNER))}); m.set({{password: {json.dumps(VALUE)}, user: 'u', pages: ['https://a.example/in', 'https://c.example/'], origins: ['https://a.example', 'https://c.example']}});"
        whole += f"process.stdout.write(JSON.stringify((() => {{ {code} }})()))"
        done = subprocess.run([node, "-e", whole], capture_output=True, text=True, timeout=20)  # fmt: skip
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    return run


def test_which_requests_may_leave(js: Callable[[str], Any]) -> None:
    word = "encodeURIComponent(p)"
    got = js(f"""
      const p = {json.dumps(VALUE)}; m.way.typed = true;
      const ask = (url, body, type, from, method = 'POST') => {{
        Object.assign(m.way, {{stopped: null, left: false}}); m.way.sentTo.clear(); m.way.keptBack.clear();
        const may = m.verdict({{request: {{url, method, postData: body || undefined, hasPostData: body !== ''}}, resourceType: type, redirectedRequestId: from}});
        return [may, m.way.stopped && m.way.stopped.kind, [...m.way.sentTo], [...m.way.keptBack], m.way.left]; }};
      const form = 'user=u&password=' + {word}, own = 'https://a.example', other = 'https://b.example';
      return {{
        own: ask(own + '/in', form, 'Document'),
        json: ask(own + '/in', JSON.stringify({{p}}), 'Fetch'),
        away: ask(other + '/in', form, 'Document'),
        forward: ask(other + '/in', form, 'Document', 'r1'),
        went: ask(other + '/in', '', 'Document', 'r1', 'GET'),
        unread: ask(other + '/in', undefined, 'Document'),
        upload: ask(other + '/in', undefined, 'Fetch'),
        service: ask(other + '/in', form, 'Fetch'),
        plain: ask('http://b.example/in', form, 'Fetch'),
        address: ask(own + '/in?' + form, '', 'Document', undefined, 'GET'),
        counter: ask(other + '/c?v=' + {word}, '', 'Image', undefined, 'GET'),
        second: ask('https://c.example/in', form, 'Document', 'r1'),
        port: ask('https://a.example:8443/in', form, 'Document'),
        saml: ask(other + '/acs', 'SAMLResponse=PHNhbWw', 'Document'),
        picture: ask(other + '/logo.png', '', 'Image', undefined, 'GET'),
      }};""")
    a, b, c = "https://a.example", "https://b.example", "http://b.example"
    del a
    assert got == {
        "own": [True, None, [], [], True],
        "json": [True, None, [], [], True],
        "away": [False, "sent_on", [], [], False],
        "forward": [False, "sent_on", [], [], False],
        "went": [True, None, [], [], False],
        "unread": [False, "sent_on", [], [], False],
        "upload": [True, None, [], [], False],
        "service": [True, None, [b], [], True],
        "plain": [False, None, [], [c], False],
        "address": [False, "in_address", [], [], False],
        "counter": [False, None, [], [b], False],
        "second": [True, None, [], [], True],
        "port": [False, "sent_on", [], [], False],
        "saml": [True, None, [], [], False],
        "picture": [True, None, [], [], False],
    }
