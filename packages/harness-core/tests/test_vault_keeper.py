"""One command lets one machine keep the vault for all, and nothing that another one has kept until then is lost."""

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from harness_cli import main
from harness_core import (
    actor,
    neighbours,
    neighbours_list,
    paths,
    vault,
    vault_keeper,
    vault_list,
    vault_store,
)
from harness_core.errors import HarnessError

FIRST, SECOND, THIRD = "First-Invented-1", "Second-Invented-2", "Third-Invented-3"
type Machines = Callable[[str], paths.HarnessPaths]

_SSH = """#!/bin/sh
while [ "$1" != "--" ]; do shift; done
at={root}/$2
echo "$2" >> {root}/trips
[ -e $at/off ] && exit 255
for last; do :; done
HOME=$at exec /bin/sh -c "$last"
"""
_HARNESS = """#!/bin/sh
at=$HOME
[ -e $at/old ] && exit 2
cd $at/shop && export XDG_CONFIG_HOME=$at/config XDG_STATE_HOME=$at/state PYTHONPATH={src}
if [ -e $at/cut ]; then {ask} | tee $at/said | grep -q names && rm $at/cut && exit 255; cat $at/said; exit 0; fi
exec {ask}
"""


@pytest.fixture
def machines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machines:
    """Three of them, `here`, `one` and `keeper`, each with a clone of one repository, and a program in the place of ssh. With `off`
    in its folder one is silent, with `old` its harness knows no vault, and with `cut` the answer to a hand-over is lost."""
    for key in actor.AGENT_ENVIRONMENT:
        monkeypatch.delenv(key, raising=False)

    def at(name: str) -> paths.HarnessPaths:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / name / "config"))
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / name / "state"))
        return paths.resolve()

    ask = f"{sys.executable} -B -c 'from harness_core import vault; vault.answer()'"
    src = ":".join(p for p in sys.path if p)
    programs = {"bin/ssh": _SSH.format(root=tmp_path)}
    for name in ("keeper", "one", "here"):
        programs[f"{name}/.local/bin/harness"] = _HARNESS.format(src=src, ask=ask)
    for name, text in programs.items():
        program = tmp_path / name
        program.parent.mkdir(parents=True)
        program.write_text(text)
        program.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    shop = tmp_path / "here/shop"
    shop.mkdir()
    # Git's own clean-up would go on in the background, while the folder is copied.
    still = ["-c", "maintenance.auto=false", "-c", "gc.auto=0"]
    for do in ("init -q", "-c user.name=x -c user.email=x@example.org commit -q --allow-empty -m first", "remote add origin https://git.example.org/x/shop.git"):  # fmt: skip
        subprocess.run(["git", *still, "-C", str(shop), *do.split()], check=True, timeout=20)  # fmt: skip
    for name, knows in (("keeper", ""), ("one", "keeper"), ("here", "keeper one")):
        if name != "here":
            shutil.copytree(shop, tmp_path / name / "shop")
        conf = at(name)
        conf.ensure_config_dir(conf.host_toml.parent)
        conf.host_toml.write_text("".join(map(row, knows.split())))
        met(conf, name)
    monkeypatch.chdir(tmp_path / "here/shop")
    return at


def met(conf: paths.HarnessPaths, name: str) -> None:
    """What the others call it. Empty as long as they have not met it."""
    with neighbours.writing(conf.state) as db:
        neighbours_list.keep(db, time.time(), called=name)


def row(name: str, leads_to: str = "") -> str:
    return f"[machines.{name}]\nssh = '{leads_to or name}'\nfolder = '~/x'\npython = 'p'\nuv = 'u'\ncheckouts = []\n"


def give(conf: paths.HarnessPaths, name: str, password: str, **more: Any) -> None:
    said: dict[str, Any] = {"kind": "test-account", "what": "the test shop"}
    fields = {"user": more.pop("user", "admin"), "password": password}
    vault.give(conf, name, fields=fields, shown=["user"], **said | more)


def tried(conf: paths.HarnessPaths, name: str, ok: bool) -> str:
    with vault.using(conf, name, what="sign-in") as entry:
        entry.worked(ok)
        return entry.fields["password"]


def lies(conf: paths.HarnessPaths, box: str) -> int:
    return len(vault_store.ids(conf, box))


def refused(code: str) -> Any:
    return pytest.raises(HarnessError, match=rf"error code={code}\b")


def test_one_command_sets_every_machine_and_brings_what_each_has_kept(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    keeper, one, here = machines("keeper"), machines("one"), machines("here")
    give(keeper, "shop-admin", FIRST)
    # Renewed once, and used.
    give(here, "mail", FIRST, page="https://mail.example/login")
    give(here, "mail", SECOND)
    assert tried(here, "mail", True) == SECOND
    # The same name and another account, and the same account under another name.
    give(here, "shop-admin", SECOND, user="clerk")
    give(here, "the-shop", FIRST)
    vault.give(one, "map", kind="service-key", what="maps", fields={"key": THIRD}, projects=["shop"])  # fmt: skip
    with vault.using(one, "map", what="look") as entry:
        entry.worked(False)
    give(one, "gone", THIRD)
    tried(one, "gone", True)
    vault.take_out(one, "gone")

    assert main(["vault", "keeper", "keeper", "--never", "codex"]) == 0
    said = capfd.readouterr().out
    assert "keeper: keeps the vault." in said
    assert "this machine: asks keeper now. 3 entries went there." in said
    assert "one: asks keeper now. 1 entry went there." in said
    assert "shop-admin is shop-admin-2 there." in said
    assert "the-shop is shop-admin there." in said
    assert not any(value in said for value in (FIRST, SECOND, THIRD))

    all_ = {row["name"]: row for row in vault.entries(here)}
    assert [*all_] == ["mail", "map", "shop-admin", "shop-admin-2"]
    assert all_["map"]["broken_at"] and all_["map"]["projects"] == ["shop"]
    assert all_["mail"]["worked_at"] and all_["mail"]["page"] == "https://mail.example/login"  # fmt: skip
    assert tried(here, "shop-admin", True) == FIRST
    assert tried(here, "shop-admin-2", True) == SECOND
    with refused("vault_broken"), vault.using(here, "map", what="look"):
        pass
    # The value before this one came along, and the list of uses, also of what is gone.
    vault.back(here, "mail")
    assert tried(here, "mail", True) == FIRST
    whats = {(row["name"], row["what"]) for row in vault.uses(here)}
    assert {("mail", "sign-in"), ("map", "look"), ("gone", "taken out")} <= whats
    # Nothing is left behind but the copies that this machine may have, and each has its own settings.
    assert lies(one, "values") == lies(here, "values") == vault.left(here) == 0
    assert lies(one, "copies") == 0 and lies(here, "copies") > 0
    assert vault.settings(one).keeper == vault.settings(here).keeper == "keeper"
    assert vault.settings(keeper).keeper == ""
    assert {vault.settings(at).never for at in (keeper, one, here)} == {("codex",)}
    # Once more changes nothing.
    assert main(["vault", "keeper", "keeper"]) == 0
    assert capfd.readouterr().out.count("no entries went there") == 2
    assert len(vault.entries(here)) == 4


def test_a_hand_over_that_is_cut_off_goes_on_with_the_same_command(
    machines: Machines, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = machines("here")
    monkeypatch.setattr(vault_list, "PAGE", 2)
    names = [f"shop-{n}" for n in range(5)]
    for n, name in enumerate(names):
        give(here, name, f"Invented-Value-{n}", user=name)
        tried(here, name, True)
    # The keeper has the first two, and this machine never hears of it.
    (tmp_path / "keeper/cut").touch()
    with refused("vault_keeper_silent"):
        vault_keeper.everywhere(here, "keeper", {}, only_here=True)
    assert vault.left(here) == 5
    done = vault_keeper.everywhere(here, "keeper", {}, only_here=True)
    assert done == {"here": {"entries": 5, "other": {}, "stay": {}}}
    rows = vault.entries(here)
    assert [row["name"] for row in rows] == names
    assert [(row["n"], row["uses"]) for row in rows] == [(1, 1)] * 5
    assert vault.left(here) == lies(here, "values") == lies(here, "copies") == 0


def test_taken_out_is_out_on_every_machine_that_has_it(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    keeper, one, here = machines("keeper"), machines("one"), machines("here")
    vault_keeper.everywhere(here, "keeper", {})
    for name in ("mail", "map"):
        give(here, name, FIRST)
        for conf in (one, here):
            tried(conf, name, True)
    assert lies(one, "copies") == lies(here, "copies") == 2
    assert main(["vault", "take-out", "mail"]) == 0
    said = capfd.readouterr().out
    assert "mail is out of the vault." in said and "did not answer" not in said
    assert lies(one, "copies") == lies(here, "copies") == 1
    # One that is off is named, and has it no longer than a day.
    (tmp_path / "one/off").touch()
    assert main(["vault", "take-out", "map"]) == 3
    said = capfd.readouterr().out
    assert "map is out of the vault." in said and "did not answer: one." in said
    assert (lies(one, "copies"), lies(here, "copies"), lies(keeper, "values")) == (1, 0, 0)  # fmt: skip


def test_whoever_renames_or_narrows_it_leaves_no_copy_of_before(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    one, here = machines("one"), machines("here")
    vault_keeper.everywhere(here, "keeper", {})
    changes = {
        "named": ["sort", "named", "shop"],
        "kept": ["give", "kept", "--kind", "service-key", "--text", "user=admin"],
        "sorted": ["sort", "sorted", "sorted", "--kind", "service-key"],
    }
    (tmp_path / "typed").write_text(SECOND)
    changes["kept"] += ["--file", f"password={tmp_path / 'typed'}"]
    for off in (False, True):
        for name, change in changes.items():
            give(here, name, FIRST)
            tried(one, name, True)
            assert lies(one, "copies") == 1
            if off:
                (tmp_path / "one/off").touch()
            assert main(["vault", *change]) == (3 if off else 0), name
            said = capfd.readouterr().out
            assert ("did not answer: one." in said) == off and lies(
                one, "copies"
            ) == off
            (tmp_path / "one/off").unlink(missing_ok=True)
            vault.take_out(here, "shop" if name == "named" else name)
            vault_store.gone(one, "copies", vault_store.ids(one, "copies"))
            with sqlite3.connect(one.state / "vault/here.sqlite3") as db:
                db.execute("DELETE FROM copies")
            db.close()


def test_a_new_password_leaves_no_copy_of_the_one_before(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """Somebody changes it because the other one has become known, or it would lock the account while the keeper is silent."""
    one, here = machines("one"), machines("here")
    vault_keeper.everywhere(here, "keeper", {})
    page = "https://shop.example/login"
    give(here, "mail", FIRST, page=page)
    (tmp_path / "typed").write_text(SECOND)
    new = ["give", "mail", "--file", f"password={tmp_path / 'typed'}"]
    for change, value in ((new, SECOND), (["back", "mail"], FIRST)):
        tried(one, "mail", True)
        assert main(["vault", *change]) == 0 and lies(one, "copies") == 0
        assert "did not answer" not in capfd.readouterr().out
        tried(one, "mail", True)
        (tmp_path / "one/off").touch()
        # It is done all the same: nobody has been shut out, and a copy ends by itself.
        assert main(["vault", *change]) == 0 and lies(one, "copies") == 1
        assert "did not answer: one. A copy of the value before" in capfd.readouterr().out  # fmt: skip
        (tmp_path / "one/off").unlink()
        assert tried(one, "mail", True) == value or change != new
    # What comes in by itself is told afterwards, by whoever has brought it in.
    vault.take_out(here, "mail")
    give(here, "mail", FIRST, page=page)
    tried(one, "mail", True)
    fields = {"user": "admin", "password": THIRD}
    done = vault.take(here, "x", what="x", fields=fields, shown=["user"], page=page)
    assert (done["name"], done["state"], lies(one, "copies")) == ("mail", "renewed", 1)
    assert vault.tell(here, done) == [] and lies(one, "copies") == 0


def test_a_machine_that_only_the_keeper_knows_hears_it_too(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    keeper, one, here = machines("keeper"), machines("one"), machines("here")
    here.host_toml.write_text(row("keeper"))
    keeper.host_toml.write_text(row("one") + row("home", "here"))
    vault_keeper.everywhere(here, "keeper", {}, only_here=True)
    vault_keeper.everywhere(one, "keeper", {}, only_here=True)
    for off in (False, True):
        give(here, "mail", FIRST)
        tried(one, "mail", True)
        if off:
            (tmp_path / "one/off").touch()
        assert main(["vault", "take-out", "mail"]) == (3 if off else 0)
        assert ("did not answer: one." in capfd.readouterr().out) == off
        assert lies(one, "copies") == off


def test_a_machine_that_nobody_had_met_yet_is_found_under_its_own_name(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    keeper, one, here = machines("keeper"), machines("one"), machines("here")
    vault_keeper.everywhere(here, "keeper", {})
    # The list names a machine as it called itself then, and nobody has given it that name.
    met(one, "")
    for through in (False, True):
        if through:
            here.host_toml.write_text(row("keeper"))
            keeper.host_toml.write_text(row("one") + row("home", "here"))
        give(here, "mail", FIRST)
        tried(one, "mail", True)
        assert "one" not in {row["machine"] for row in vault.uses(here, "mail")}
        assert main(["vault", "take-out", "mail"]) == 0, capfd.readouterr().out
        assert lies(one, "copies") == 0
    give(here, "mail", FIRST)
    tried(one, "mail", True)
    (tmp_path / "one/off").touch()
    assert main(["vault", "take-out", "mail"]) == 3
    assert "did not answer: " in capfd.readouterr().out


def test_another_machine_that_has_its_name_here_does_not_answer_for_it(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    one, here = machines("one"), machines("here")
    vault_keeper.everywhere(here, "keeper", {})
    give(here, "mail", FIRST)
    tried(one, "mail", True)
    here.host_toml.write_text(row("keeper") + row("one", "keeper"))
    assert main(["vault", "take-out", "mail"]) == 3
    assert "did not answer: one." in capfd.readouterr().out and lies(one, "copies")


def test_the_keeper_itself_can_say_it_under_the_name_that_the_others_have_for_it(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    keeper, one, here = machines("keeper"), machines("one"), machines("here")
    met(keeper, "")
    keeper.host_toml.write_text(row("one") + row("home", "here"))
    machines("keeper")
    give(here, "mail", FIRST)
    assert main(["vault", "keeper", "kepper"]) == 3
    assert "None of the machines that this one knows gets to a vault under the name kepper" in capfd.readouterr().err  # fmt: skip
    # The name of another machine that is not this one will not do either.
    one.host_toml.write_text(row("keeper") + row("two", "here"))
    assert main(["vault", "keeper", "two"]) == 3
    assert not any(at.vault_toml.exists() for at in (keeper, one, here))
    capfd.readouterr()
    assert main(["vault", "keeper", "keeper"]) == 0
    said = capfd.readouterr().out
    assert "this machine: keeps the vault." in said
    assert "home: asks keeper now. 1 entry went there." in said
    assert vault.settings(one).keeper == vault.settings(here).keeper == "keeper"
    assert vault.settings(keeper).keeper == ""


def test_what_is_the_same_only_by_its_value_stays_two(machines: Machines) -> None:
    keeper, here = machines("keeper"), machines("here")
    give(keeper, "shop-admin", FIRST)
    # For one project, and the other is for all. And one that anybody may read, while the other is hidden.
    give(here, "mail", FIRST, kind="service-key")
    vault.give(keeper, "number", kind="fact", what="x", fields={"value": THIRD}, shown=["value"])  # fmt: skip
    vault.give(here, "map", kind="service-key", what="x", fields={"value": THIRD})
    vault_keeper.everywhere(here, "keeper", {})
    kinds = {row["name"]: row["kind"] for row in vault.entries(here)}
    assert kinds == {
        **{"shop-admin": "test-account", "mail": "service-key"},
        **{"number": "fact", "map": "service-key"},
    }
    assert [row["projects"] == [] for row in vault.entries(here)].count(True) == 0


def test_a_copy_under_an_earlier_name_is_found_when_it_is_taken_out(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    one, here = machines("one"), machines("here")
    vault_keeper.everywhere(here, "keeper", {})
    give(here, "first", FIRST)
    tried(one, "first", True)
    (tmp_path / "one/off").touch()
    for was, to in (("first", "second"), ("second", "third")):
        assert main(["vault", "sort", was, to]) == 3
        assert "did not answer: one." in capfd.readouterr().out
    # Meanwhile something else has got the name that was free.
    give(here, "first", SECOND)
    assert main(["vault", "take-out", "third"]) == 3
    assert "did not answer: one." in capfd.readouterr().out and lies(one, "copies")
    (tmp_path / "one/off").unlink()
    give(here, "third", THIRD)
    assert main(["vault", "take-out", "third"]) == 0 and not lies(one, "copies")
    assert tried(one, "first", True) == SECOND


def test_a_word_from_a_message_has_the_name_that_it_got_elsewhere(
    machines: Machines, tmp_path: Path
) -> None:
    one, here = machines("one"), machines("here")
    vault_keeper.everywhere(here, "keeper", {})

    def typed(value: str) -> None:
        vault.take(one, "chat password", what="x", fields={"value": value}, at="now", thread="t")  # fmt: skip

    def names() -> dict[tuple[str, str], list[str]]:
        return vault.typed_names(one, [("t", "now")])

    typed(FIRST)
    assert names() == {("t", "now"): ["chat-password"]}
    vault.sort(here, "chat-password", "shop", kind="service-key", what="the shop")
    assert names() == {("t", "now"): ["shop"]}
    vault.take_out(here, "shop")
    assert names() == {}
    # If that machine is off just then, whoever takes the old name is led to the new one.
    typed(SECOND)
    (tmp_path / "one/off").touch()
    vault.sort(here, "chat-password", "shop", kind="service-key", what="the shop")
    with (
        refused("vault_unknown near=shop"),
        vault.using(one, "chat-password", what="x"),
    ):
        pass


def test_what_cannot_go_stays_and_is_said(
    machines: Machines, capfd: pytest.CaptureFixture[str]
) -> None:
    here = machines("here")
    give(here, "lost", FIRST)
    give(here, "mail", SECOND)
    with sqlite3.connect(here.state / "vault/vault.sqlite3") as db:
        [lost] = db.execute("SELECT id FROM given WHERE name = 'lost'").fetchone()
    db.close()
    vault_store.gone(here, "values", [lost])
    assert main(["vault", "keeper", "keeper", "--here"]) == 3
    said = capfd.readouterr().out
    assert "1 entry went there" in said and "lost stays: The list has it" in said
    assert main(["vault"]) == 0
    assert "1 entry of this machine from before" in capfd.readouterr().out


def test_each_machine_says_why_it_is_not_set(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    def run() -> str:
        assert main(["vault", "keeper", "keeper"]) == 3
        return capfd.readouterr().out

    one, here = machines("one"), machines("here")
    (tmp_path / "one/off").touch()
    assert "one: not set. It did not answer." in run()
    assert vault.settings(here).keeper == "keeper"
    (tmp_path / "one/off").rename(tmp_path / "one/old")
    assert "one: not set. Its harness is older." in run()
    (tmp_path / "one/old").unlink()
    one.host_toml.unlink()
    assert "one: not set. host.toml has no [machines.keeper] there." in run()
    # The same name leads to another machine from there.
    one.host_toml.write_text(row("keeper", "here"))
    assert "one: not set. From there, keeper leads to another" in run()
    one.host_toml.write_text(row("keeper") + row("two", "keeper"))
    one.vault_toml.write_text("keeper = 'two'\n")
    assert "one: not set. It asks two already." in run()
    assert "no" not in vault_keeper.look(here)["one"]


def test_nothing_changes_if_the_keeper_itself_will_not_do(
    machines: Machines, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper, here = machines("keeper"), machines("here")
    give(here, "mail", FIRST)

    def tries(code: str, name: str = "keeper", **lists: list[str]) -> None:
        with refused(code):
            vault_keeper.everywhere(here, name, lists)
        assert not here.vault_toml.exists() and vault.left(here) == 0
        assert len(vault.entries(here)) == 1

    tries("vault_keeper_nobody", "nowhere")
    (tmp_path / "keeper/off").touch()
    tries("vault_keeper_silent")
    (tmp_path / "keeper/off").unlink()
    tries("vault_settings", users=["cloude"])
    keeper.host_toml.write_text(row("two"))
    keeper.vault_toml.write_text("keeper = 'two'\n")
    tries("vault_keeper_has_one")
    keeper.vault_toml.unlink()
    # An agent lets nobody in, and one that is not let in does nothing.
    monkeypatch.setenv("CLAUDECODE", "1")
    tries("vault_let_in", users=["claude", "shell", "antigravity"])
    monkeypatch.delenv("CLAUDECODE")
    monkeypatch.setenv("CODEX_THREAD_ID", "x")
    with refused("vault_not_for_you"):
        vault_keeper.everywhere(here, "keeper", {})
    monkeypatch.delenv("CODEX_THREAD_ID")
    vault_keeper.everywhere(here, "keeper", {"users": ["claude", "shell", "antigravity"]})  # fmt: skip
    assert "antigravity" in vault.settings(keeper).users


def test_whoever_asks_a_machine_that_is_no_keeper_any_more_hears_it(
    machines: Machines, capfd: pytest.CaptureFixture[str]
) -> None:
    one, here = machines("one"), machines("here")
    here.vault_toml.write_text("keeper = 'one'\n")
    one.vault_toml.write_text("keeper = 'keeper'\n")
    assert main(["vault"]) == 3
    assert "asks keeper itself" in capfd.readouterr().err


def test_how_it_stands(
    machines: Machines, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    one, here = machines("one"), machines("here")
    give(here, "mail", FIRST)
    give(one, "map", SECOND)
    one.vault_toml.write_text("keeper = 'keeper'\n")
    assert main(["vault", "keeper"]) == 0
    said = capfd.readouterr().out.splitlines()
    assert said == [
        "this machine: keeps a vault itself, with 1 entry.",
        "keeper: keeps a vault itself, with no entries.",
        "one: asks keeper. 1 entry still there: `harness vault keeper keeper` hands over.",
    ]
    assert main(["vault", "--json", "keeper"]) == 0
    assert json.loads(capfd.readouterr().out.splitlines()[-1])["one"]["entries"] == 1
    assert main(["vault", "keeper", "--never", "codex"]) == 3
    # Two looks, and each has asked every machine once.
    assert sorted((tmp_path / "trips").read_text().split()) == ["keeper"] * 2 + ["one"] * 2  # fmt: skip
