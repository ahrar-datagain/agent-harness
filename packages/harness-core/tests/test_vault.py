"""What a person gives once is used by its name, by whoever may, and is never shown."""

import inspect
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from harness_cli import main
from harness_core import (
    actor,
    masked,
    paths,
    vault,
    vault_ask,
    vault_list,
)
from harness_core.errors import HarnessError

VALUE = "Invented+Pass/77 é!"
ME = vault.Who("claude", "thread-1", "one", "shop")


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, the_vault: Any) -> paths.HarnessPaths:  # fmt: skip
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    be(monkeypatch)
    conf = paths.resolve()
    the_vault.let_in(conf)
    return conf


def be(monkeypatch: pytest.MonkeyPatch, **who: str) -> None:
    def me(conf: paths.HarnessPaths) -> vault.Who:
        return ME._replace(**who)

    monkeypatch.setattr(vault, "who", me)


def settings(conf: paths.HarnessPaths, text: str) -> None:
    conf.ensure_config_dir(conf.vault_toml.parent)
    conf.vault_toml.write_text(text)


def typed(password: str) -> dict[str, str]:
    return {"user": "cloud@example.org", "password": password}


def give(
    conf: paths.HarnessPaths, name: str = "shop-admin", **more: Any
) -> dict[str, Any]:
    said: dict[str, Any] = {
        "kind": "test-account",
        "what": "the shop's test site",
        "fields": typed(VALUE),
        "shown": ["user"],
    }
    return vault.give(conf, name, **said | more)


def nothing_lies_here(conf: paths.HarnessPaths, *values: str) -> None:
    every = [*conf.state.rglob("*"), *conf.keys_dir.parent.rglob("*")]
    for file in (one for one in every if one.is_file()):
        for value in (VALUE, *values):
            assert value.encode() not in file.read_bytes(), file
        assert file.stat().st_mode & 0o077 == 0, file


def refused(code: str) -> Any:
    return pytest.raises(HarnessError, match=f"^{code}$|code={code}\\b|{code}")


SHOW = "import os, sys; v = os.environ['X']; "


def test_a_value_is_used_and_nothing_of_ours_holds_it(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str]
) -> None:
    give(conf)
    code = SHOW + "print('got', v == sys.argv[1]); sys.exit(7)"
    place = [vault.Place("X", "password")]
    command = [sys.executable, "-c", code, VALUE]
    assert vault.run(conf, "shop-admin", command, place, limit=20) == 7
    assert "got True" in capfd.readouterr().out
    nothing_lies_here(conf)
    [row] = vault.entries(conf)
    assert VALUE not in json.dumps(row, ensure_ascii=False)
    assert (row["used_by"], row["uses"], row["used_on"]) == ("claude", 1, "one")
    assert vault.read(conf, "shop-admin") == {"user": "cloud@example.org"}


@pytest.mark.parametrize("to", ["stdout", "stderr"])
def test_what_a_command_prints_is_masked_in_every_known_spelling(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str], to: str
) -> None:
    give(conf)
    code = SHOW + (
        "import base64, json, urllib.parse as u, time\n"
        "b = base64.b64encode\n"
        "all_ = [v, json.dumps(v), json.dumps(v, ensure_ascii=False), u.quote(v), u.quote(v, safe=''), u.quote_plus(v)]\n"
        "all_ += [b(('x' * n + ':' + v + '\\n').encode()).decode() for n in range(4)]\n"
        "all_ += [v.encode().hex(), v.encode().hex().upper()]\n"
        f"for one in all_: print('<' + one + '>', file=sys.{to})\n"
        f"for sign in v: sys.{to}.write(sign); sys.{to}.flush(); time.sleep(0.002)\n"
        f"print('end', file=sys.{to})"
    )
    vault.run(conf, "shop-admin", [sys.executable, "-c", code], [vault.Place("X", "password")], limit=20)  # fmt: skip
    said = getattr(capfd.readouterr(), "out" if to == "stdout" else "err")
    assert said.count("[vault value removed]") == 13 and said.endswith("end\n")
    for part in masked.spellings(VALUE):
        assert part.decode() not in said


def test_who_may_and_for_which_project(conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    give(conf)
    give(conf, "mail-key", kind="service-key", fields={"key": VALUE}, shown=[])
    be(monkeypatch, project="other")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields["password"] == VALUE and VALUE not in repr(entry)
    with refused("vault_other_project"), vault.using(conf, "mail-key", what="look"):
        pass
    settings(conf, "never = ['codex']\n")
    be(monkeypatch, agent="codex")
    for what in (vault.entries, vault.uses):
        with refused("vault_not_for_you"):
            what(conf)
    with refused("vault_not_for_you"), vault.using(conf, "shop-admin", what="look"):
        pass
    settings(conf, 'users = ["codex"]\n')
    assert len(vault.entries(conf)) == 2
    be(monkeypatch)
    with refused("vault_not_for_you"):
        vault.entries(conf)


def test_a_wrong_password_is_tried_once_and_the_next_one_works(conf: paths.HarnessPaths) -> None:  # fmt: skip
    give(conf)
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        give(conf, fields=typed("Newer-Invented-1"))
        entry.worked(False)
    # It was the older value that didn't work, not the one that came meanwhile.
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        assert entry.fields["password"] == "Newer-Invented-1"
        entry.worked(False)
    with refused("vault_broken"), vault.using(conf, "shop-admin", what="sign-in"):
        pass
    assert vault.entries(conf)[0]["broken"]
    give(conf)
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        entry.worked(True)
    [row] = vault.entries(conf)
    assert row["worked_at"] and not row["broken"] and row["uses"] == 3


def test_the_older_value_can_be_brought_back(conf: paths.HarnessPaths) -> None:
    first = typed("First-Invented-1")
    give(conf, fields=first)
    with refused("vault_no_older"):
        vault.back(conf, "shop-admin")
    one = stands(conf)[2]
    give(conf)
    # What was only said of it since then is no older value.
    vault.sort(conf, "shop-admin", "shop-admin", what="the shop")
    two = stands(conf)[2]
    vault.back(conf, "shop-admin")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields == first and entry.version == one != two
    # Whoever went back by mistake goes the same way again.
    vault.back(conf, "shop-admin")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields["password"] == VALUE and entry.version == two
    assert vault.entries(conf)[0]["what"] == "the shop"


def test_taken_out_means_gone(conf: paths.HarnessPaths) -> None:
    give(conf)
    before = stands(conf)[2]
    vault.take_out(conf, "shop-admin")
    assert vault.entries(conf) == []
    with refused("vault_unknown"), vault.using(conf, "shop-admin", what="look"):
        pass
    # The server counts from one again. So whoever still has a session of the one before must not take it for the same.
    give(conf)
    assert stands(conf)[2] != before
    with refused("vault_no_older"):
        vault.back(conf, "shop-admin")


def test_harness_creds_has_no_way_to_it(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str]
) -> None:
    give(conf)
    assert main(["creds", "list"]) == 0
    assert json.loads(capfd.readouterr().out)["credentials"] == []
    for name in ("shop-admin", "vault:shop-admin:1"):
        assert main(["creds", "exec", name, "--env", "X", "--", "env"]) != 0
        main(["creds", "delete", name])
    main(["creds", "prune"])
    said = capfd.readouterr()
    assert VALUE not in said.out + said.err
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields["password"] == VALUE


@pytest.mark.parametrize(
    ("code", "more"),
    [
        ("vault_name", {"name": "Shop Admin"}),
        ("vault_name", {"name": "../x"}),
        ("vault_kind", {"kind": "password"}),
        ("vault_not_ready", {"kind": "release-key"}),
        ("vault_not_ready", {"kind": "live-sign-in"}),
        ("vault_fact_hidden", {"kind": "fact"}),
        ("vault_hidden", {"shown": ["user", "password"]}),
        ("vault_field", {"shown": ["pin"]}),
        ("vault_empty", {"fields": {"user": "a", "password": " \n"}}),
        ("vault_too_large", {"fields": {"user": "a", "password": "x" * 70_000}}),
        ("vault_short", {"fields": {"user": "a", "password": "abc"}}),
        ("vault_what", {"what": " "}),
        ("vault_value_in_words", {"what": f"the shop, {VALUE}"}),
        ("vault_page", {"page": "http://example.org/login"}),
        ("vault_page", {"page": "https://" + "name:word" + "@example.org"}),
        ("vault_page", {"page": "https://"}),
        ("vault_page", {"page": "javascript:alert(1)"}),
    ],
)
def test_what_is_refused_leaves_nothing(conf: paths.HarnessPaths, code: str, more: dict[str, Any]) -> None:  # fmt: skip
    with refused(code):
        give(conf, **more)
    assert vault.entries(conf) == []


def test_a_hidden_value_never_comes_under_a_name_that_may_be_read(conf: paths.HarnessPaths) -> None:  # fmt: skip
    give(conf)
    for more in (
        {"kind": "fact", "field": "user"},
        {"field": "user"},
        {"kind": "fact", "texts": {"password": "x"}},
        {"kind": "fact", "field": "pin", "texts": {"pin": "x"}},
    ):
        with refused("vault_field_taken"):
            vault.sort(conf, "shop-admin", "other", **more)  # pyright: ignore[reportArgumentType]
        with refused("vault_field_taken"):
            vault.sort(conf, "shop-admin", "shop-admin", **more)  # pyright: ignore[reportArgumentType]
    vault.sort(conf, "shop-admin", "other", field="pin", texts={"user": "b"})
    assert vault.read(conf, "other") == {"user": "b"}
    with refused("vault_unknown near=other"):
        vault.read(conf, "shop-admin")
    with refused("vault_unknown near=other"):
        vault.read(conf, "othr")


def test_only_a_person_opens_it_to_more(conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    key: dict[str, Any] = {"kind": "service-key", "fields": {"key": VALUE}, "shown": []}
    give(conf, **key)
    with refused("vault_loosened"):
        give(conf, **key, projects=["shop", "other"])
    with refused("vault_loosened"):
        give(conf, **key | {"kind": "unsorted"})
    be(monkeypatch, agent="shell")
    give(conf, **key, projects=["shop", "other"])
    assert vault.entries(conf)[0]["projects"] == ["other", "shop"]


def test_a_new_password_leaves_the_rest_as_it_was(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = "https://shop.example/login"
    be(monkeypatch, agent="shell")
    both: dict[str, Any] = {"fields": typed(VALUE) | {"pin": "In-Pin"}, "page": page}
    give(conf, kind="unsorted", projects=["shop", "other"], **both)
    be(monkeypatch)
    new = typed("Second-Invented-2")
    del new["user"]
    with pytest.raises(HarnessError) as caught:
        vault.give(conf, "shop-admin", fields=new)
    assert (caught.value.code, caught.value.detail["field"]) == ("vault_missing", "pin")
    vault.give(conf, "shop-admin", fields=new | {"pin": "In-Pin-2"})
    [row] = vault.entries(conf)
    assert (row["kind"], row["what"]) == ("unsorted", "the shop's test site")
    assert row["projects"] == ["other", "shop"]
    assert row["fields"] == {"password": True, "pin": True, "user": False}
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.page == page and entry.fields["user"] == "cloud@example.org"
        assert entry.fields["password"] == "Second-Invented-2"


def test_an_older_password_comes_back_with_its_own_page(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    be(monkeypatch, agent="shell")
    give(conf, page="https://old.example/login")
    give(conf, page="https://new.example/login", fields=typed("Second-Invented-2"))
    vault.back(conf, "shop-admin")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.page == "https://old.example/login"
        assert entry.fields["password"] == VALUE


def test_whoever_only_says_what_it_is_gives_no_new_value(conf: paths.HarnessPaths) -> None:  # fmt: skip
    """A site has refused it. Another page, kind or name does not make a password right."""
    give(conf, chat=True)
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        entry.worked(False)
    [before] = vault.entries(conf)
    vault.sort(conf, "shop-admin", "shop-admin", page="https://other.example/login")
    vault.sort(conf, "shop-admin", "shop-admin", what="the other shop")
    [row] = vault.entries(conf)
    assert row["broken"] and before["broken"] and row["at"] == before["at"]
    assert (row["pages"], row["what"], row["chat"]) == (["https://other.example/login"], "the other shop", True)  # fmt: skip
    vault.sort(conf, "shop-admin", "other-shop")
    with refused("vault_broken"), vault.using(conf, "other-shop", what="x"):
        pass
    # The same password given once more is a new one: somebody can have changed it back on the site.
    give(conf, "other-shop")
    with vault.using(conf, "other-shop", what="x") as entry:
        assert entry.fields["password"] == VALUE


def test_a_late_word_changes_nothing_for_the_value_that_is_there(conf: paths.HarnessPaths) -> None:  # fmt: skip
    give(conf)
    with vault.using(conf, "shop-admin", what="slow") as slow:
        with vault.using(conf, "shop-admin", what="quick") as quick:
            quick.worked(False)
        slow.worked(True)
    with refused("vault_broken"), vault.using(conf, "shop-admin", what="next"):
        pass
    # Nor does a no for the one before, after the one that is there was refused as well.
    give(conf, fields=typed("Second-Invented-2"))
    with vault.using(conf, "shop-admin", what="quick") as quick:
        quick.worked(False)
    slow.worked(False)
    with refused("vault_broken"), vault.using(conf, "shop-admin", what="next"):
        pass


def test_a_no_belongs_to_the_value_whatever_it_is_called_by_now(conf: paths.HarnessPaths) -> None:  # fmt: skip
    def runs(ref: str = "", at: float = 0) -> None:
        assert vault.run(conf, "shop-web", ["true"], [vault.Place("X")], limit=20) == 0
        with vault._here(conf) as db:  # pyright: ignore[reportPrivateUsage]
            if ref:
                db.execute("UPDATE commands SET ref = ?, at = ?", (ref, int(at)))

    give(conf, "shop-web")
    runs()
    vault.sort(conf, "shop-web", "shop-admin")
    assert vault.worked(conf, "shop-web", False) and vault.entries(conf)[0]["broken"]
    # Sorted again it is still the same value, and the version of before has written down the number of the use.
    vault.sort(conf, "shop-admin", "shop-web")
    with refused("vault_broken"):
        runs()
    give(conf, "shop-web", fields=typed("Second-Invented-2"))
    runs("a" * 32, time.time() - 900)
    with refused("vault_not_noted"):
        vault.worked(conf, "shop-web", False)
    runs("a" * 32, time.time() + 1)
    assert vault.worked(conf, "shop-web", False) and vault.entries(conf)[0]["broken"]


def test_who_asks_is_read_from_the_program_that_runs_it(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()
    repo = tmp_path / "shop"
    repo.mkdir()
    git = ["git", "-c", "user.name=x", "-c", "user.email=x@example.org", "-C"]
    empty = [*git, str(repo), "commit", "-q", "--allow-empty", "-m", "x"]
    tree = [*git, str(repo), "worktree", "add", "-q", str(tmp_path / "elsewhere")]
    for one in (["git", "init", "-q", str(repo)], empty, tree):
        subprocess.run(one, check=True, timeout=20)
    for key in actor.AGENT_ENVIRONMENT:
        monkeypatch.delenv(key, raising=False)
    seen: dict[str, str] = {}
    for sign, agent in (
        ("", "shell"),
        ("CLAUDECODE", "claude"),
        ("CODEX_THREAD_ID", "codex"),
        ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
        ("T3CODE_THREAD_ID", "t3"),
    ):
        with monkeypatch.context() as patch:
            patch.chdir(tmp_path / "elsewhere")
            if sign:
                patch.setenv(sign, "x")
            me = vault.who(conf)
        assert (me.agent, me.project.partition("#")[0]) == (agent, "shop"), sign
        assert me.machine == socket.gethostname()
        seen[agent] = me.thread
    assert seen["t3"] == "x"
    # Claude started by Codex is Codex here, so it gets nothing.
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CODEX_THREAD_ID", "x")
    assert vault.who(conf).agent == "codex"

    def called(state: Path) -> str:
        return "called-by-others"

    monkeypatch.setattr("harness_core.neighbours.name_here", called)
    assert vault.who(conf).machine == "called-by-others"


def test_what_a_stolen_machine_has_used_is_whole(conf: paths.HarnessPaths, the_vault: Any) -> None:  # fmt: skip
    for name in ("early", "often"):
        give(conf, name)
        for _ in range(4):
            with vault.using(conf, name, what="look"):
                pass
    the_vault.let_in(conf, "two")
    with vault.using(conf, "often", what="look"):
        pass
    rows, others = vault.used_on(conf, "one")
    assert [(row["name"], row["uses"]) for row in rows] == [("often", 4), ("early", 4)]
    assert others == []
    assert vault.used_on(conf, "gone") == ([], ["one", "two"])


def test_many_at_once_lose_nothing(conf: paths.HarnessPaths) -> None:
    wrong: list[BaseException] = []

    def one(at: int) -> None:
        try:
            give(conf, fields={"user": "a", "password": f"Invented-Number-{at}"})
            with vault.using(conf, "shop-admin", what="look") as entry:
                assert entry.fields["password"].startswith("Invented-Number-")
        except BaseException as exc:
            wrong.append(exc)

    threads = [threading.Thread(target=one, args=(at,)) for at in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not wrong
    assert len(vault.uses(conf)) == 6
    back = {stands(conf)[2]}
    for _ in range(2):
        vault.back(conf, "shop-admin")
        back.add(stands(conf)[2])
    assert len(back) == 2


@pytest.mark.parametrize("many", [12])
def test_many_programs_at_once_get_what_they_ask_for(
    conf: paths.HarnessPaths, tmp_path: Path, many: int
) -> None:
    """On two cores, and all of them are the first ones that ever use it."""
    code = (
        "import os, sys, time, pathlib\n"
        "if hasattr(os, 'sched_setaffinity'): os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])\n"
        "from harness_core import paths, vault\n"
        "at, go = int(sys.argv[1]), pathlib.Path(sys.argv[2])\n"
        "conf = paths.resolve()\n"
        "vault.who = lambda conf: vault.Who('claude', 't', 'one', 'shop')\n"
        "print('ready', flush=True)\n"
        "while not go.exists(): time.sleep(0.01)\n"
        "for n in range(3):\n"
        "    vault.give(conf, f'of-{at}', kind='service-key', what='x', fields={'key': f'Invented-{at}-{n}'})\n"
        "    vault.entries(conf)\n"
        "    with vault.using(conf, f'of-{at}', what='look') as entry:\n"
        "        assert entry.fields == {'key': f'Invented-{at}-{n}'}\n"
        "        entry.worked(True)\n"
    )
    env = os.environ | {"PYTHONPATH": ":".join(p for p in sys.path if p)}
    all_ = [
        subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(n), str(tmp_path / "go")],
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for n in range(many)
    ]
    for one in all_:
        assert one.stdout and one.stdout.readline() == "ready\n"
    before = time.monotonic()
    (tmp_path / "go").touch()
    assert [one.communicate(timeout=60)[1] for one in all_] == [""] * many
    assert time.monotonic() - before < 30
    assert len(vault.entries(conf)) == many


def test_the_list_costs_the_same_with_many(conf: paths.HarnessPaths, the_vault: Any) -> None:  # fmt: skip
    give(conf)
    the_vault.asked.clear()
    vault.entries(conf)
    one = [*the_vault.asked]
    for n in range(40):
        give(conf, f"more-{n}")
    the_vault.asked.clear()
    assert len(vault.entries(conf)) == 41 and the_vault.asked == one
    assert not any("vault/data/open" in line for line in one)


@pytest.mark.parametrize(
    "text",
    [
        "keeper",
        "[vault]\nkeeper = 'x'",
        "keper = 'x'",
        "users = ['cloude']",
        "users = 'claude'",
    ],
)
def test_a_wrong_setting_opens_nothing(conf: paths.HarnessPaths, text: str) -> None:
    settings(conf, text)
    with refused("vault_settings"):
        vault.entries(conf)


def test_a_line_from_before_there_was_a_server_says_nothing(conf: paths.HarnessPaths) -> None:  # fmt: skip
    settings(conf, "keeper = 'nowhere'\nusers = ['claude']\n")
    assert vault.entries(conf) == [] and vault.settings(conf).users == ("claude",)


def test_nobody_gets_anything_if_the_server_is_silent_or_shuts_this_machine_out(
    conf: paths.HarnessPaths, the_vault: Any
) -> None:
    give(conf)
    with vault.using(conf, "shop-admin", what="before") as entry:
        pass
    nothing_lies_here(conf)
    new = {"label": "Mail key", "what": "x", "fields": {"key": "Typed-Invented-2"}}
    for code in ("vault_silent", "vault_machine_shut"):
        the_vault.off, the_vault.shut = code == "vault_silent", code != "vault_silent"
        for ask in (
            lambda: vault.entries(conf),
            lambda: vault.read(conf, "shop-admin"),
            lambda: vault.using(conf, "shop-admin", what="x").__enter__(),
            lambda: vault.take(conf, **new),  # pyright: ignore[reportArgumentType]
            lambda: entry.worked(False),
        ):
            with refused(code):
                ask()
    nothing_lies_here(conf, "Typed-Invented-2")
    the_vault.off = the_vault.shut = False
    assert [row["name"] for row in vault.entries(conf)] == ["shop-admin"]


def test_a_sign_in_that_somebody_else_could_read_or_hear_is_not_used(
    conf: paths.HarnessPaths, the_vault: Any
) -> None:
    file = conf.keys_dir / "vault-server.json"
    good = json.loads(file.read_text())
    for said, code in (
        ({"address": good["address"].replace("http://127.0.0.1", "ftp://x")}, "vault_sign_in_file"),
        ({"secret": 1}, "vault_sign_in_file"),
    ):  # fmt: skip
        file.write_text(json.dumps(good | said))
        with refused(code):
            vault.entries(conf)
    file.write_text(json.dumps(good))
    # A machine of the network that is neither this one nor one of Tailscale.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("ipaddress.IPv4Address.is_loopback", False)
        with refused("vault_open_line"):
            vault.entries(conf)
    assert not [one for one in the_vault.asked if "log" in one]
    file.chmod(0o644)
    with refused("vault_sign_in_file"):
        vault.entries(conf)
    file.unlink()
    with refused("vault_nowhere"):
        vault.entries(conf)


def test_who_is_cut_off_or_beaten_to_it_leaves_it_whole(
    conf: paths.HarnessPaths, the_vault: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    real, seen = vault_ask.Server.say, list[str]()

    def cut(self: Any, name: str, notes: Any) -> bool:
        seen.append(name)
        raise HarnessError("vault_silent")

    # The value is there, and the word on what it is for the list is not.
    monkeypatch.setattr(vault_ask.Server, "say", cut)
    with refused("vault_silent"):
        give(conf, what="other words", fields=typed("Second-Invented-2"))
    monkeypatch.setattr(vault_ask.Server, "say", real)
    assert seen and vault.entries(conf)[0]["what"] == "other words"
    # A move under another name that was cut off before the older one went.
    gone = vault_ask.Server.gone
    monkeypatch.setattr(vault_ask.Server, "gone", cut)
    with pytest.raises(TypeError):
        vault.sort(conf, "shop-admin", "shop")
    monkeypatch.setattr(vault_ask.Server, "gone", gone)
    assert len(vault.entries(conf)) == 2
    # And a new password under the older name, given while it was going, is not taken away with it.
    look, once = vault_ask.Server.look, [True]

    def given(self: Any, name: str) -> Any:
        if once and once.pop():
            give(conf, fields=typed("Quick-Invented-3"))
        return look(self, name)

    monkeypatch.setattr(vault_ask.Server, "look", given)
    vault.sort(conf, "shop-admin", "shop")
    with vault.using(conf, "shop", what="x") as entry:
        assert entry.fields["password"] == "Quick-Invented-3"
    assert [row["name"] for row in vault.entries(conf)] == ["shop"]
    # Somebody has changed it between the look and the word.
    put, first = vault_ask.Server.put, [True]

    def beaten(self: Any, held: Any) -> None:
        if first.pop() if first else False:
            put(self, held._replace(values={"user": "x", "password": "Quicker-Invented"}))  # fmt: skip
        put(self, held)

    monkeypatch.setattr(vault_ask.Server, "put", beaten)
    vault.site(conf, "shop", add=SHOP)
    with vault.using(conf, "shop", what="x") as entry:
        assert entry.fields["password"] == "Quicker-Invented" and entry.page == SHOP


def test_what_somebody_put_in_by_hand_is_for_nobody(
    conf: paths.HarnessPaths, the_vault: Any
) -> None:
    with vault_ask.Server(conf, ME) as v:
        v.put(vault_ask.Held("by-hand", 0, {}, {"password": VALUE}, {}))
    assert vault.listing(conf) == ([], 0, ["by-hand"])
    for ask in (vault.read, vault.back, vault.take_out, give):
        with refused("vault_by_hand"):
            ask(conf, "by-hand")
    # A password that a person changes there is a new one, and the no for the one before does not count for it.
    give(conf)
    with vault.using(conf, "shop-admin", what="x") as entry:
        entry.worked(False)
    with vault_ask.Server(conf, ME) as v:
        held = v.get("shop-admin", why="said: look")
        body = {"options": {"cas": 1}, "data": typed("Hand-Invented-5") | {"_about": held.about}}  # fmt: skip
        v._ask("POST", "vault/data/open/shop-admin", body, why="said: by hand")  # pyright: ignore[reportPrivateUsage]
    with vault.using(conf, "shop-admin", what="x") as entry:
        assert entry.fields["password"] == "Hand-Invented-5"
        # What a person notes there stays, a broken line stops nobody, and a field that they add is hidden.
        with vault_ask.Server(conf, ME) as v:
            v.say("shop-admin", {"owner": "Accounts team", "pages": "[", "projects.1": "x"})  # fmt: skip
            held = v.get("shop-admin", why="said: look")
            body = {"options": {"cas": held.version}, "data": {**held.values, "pin": "Pin-Invented-6", "_about": held.about}}  # fmt: skip
            assert [row["name"] for row in vault.entries(conf)] == ["shop-admin"]
            v._ask("POST", "vault/data/open/shop-admin", body, why="said: by hand")  # pyright: ignore[reportPrivateUsage]
            assert v.look("shop-admin").notes["owner"] == "Accounts team"
    with vault.using(conf, "shop-admin", what="x") as entry:
        assert {*entry.hidden} == {"password", "pin"}
    # And a card with that name takes none away.
    got = vault.take(conf, "By hand", what="x", fields={"key": "Typed-Invented-2"})
    assert got["name"] == "by-hand-2"


def test_the_command(
    conf: paths.HarnessPaths,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file = tmp_path / "typed"
    file.write_text(VALUE + "\n")
    made = ["vault", "give", "shop-admin", "--kind", "test-account", "--for", "the test shop", "--page", "https://example.org/login"]  # fmt: skip
    assert main([*made, "--text", "user=cloud@example.org", "--file", f"password={file}", "--from-chat"]) == 0  # fmt: skip
    said = capfd.readouterr().out
    assert "is in the vault" in said and "still stands" in said and VALUE not in said
    show = ["--", sys.executable, "-c", SHOW + "print(v, v == open(sys.argv[1]).read().strip())", str(file)]  # fmt: skip
    # The options stand behind the name, as most people type them.
    assert main(["vault", "run", "shop-admin", "--env", "X", *show]) == 0
    assert capfd.readouterr().out == "[vault value removed] True\n"
    look = "import os; print(open(os.environ['F']).read())"
    assert main(["vault", "run", "shop-admin", "--file", "F=password", "--", sys.executable, "-c", look]) == 0  # fmt: skip
    assert capfd.readouterr().out == "[vault value removed]\n"
    assert not list((conf.state / "creds" / "tmp").iterdir())
    assert main(["vault"]) == 0
    said = capfd.readouterr().out
    assert "shop-admin: the test shop" in said and "2 in all" in said and "typed into a chat" in said  # fmt: skip
    assert main(["vault", "read", "shop-admin"]) == 0
    assert capfd.readouterr().out == "user: cloud@example.org\n"
    assert main(["vault", "uses"]) == 0
    assert "by claude on one, shop" in capfd.readouterr().out
    assert main(["vault", "uses", "--machine", "elsewhere"]) == 0
    assert "These have: one." in capfd.readouterr().out
    assert main(["vault"]) == 0
    assert "nobody said whether it worked" in capfd.readouterr().out
    assert main(["vault", "worked", "shop-admin", "yes"]) == 0
    assert main(["vault"]) == 0
    assert "worked 0" in capfd.readouterr().out
    assert main(["vault", "worked", "shop-admin", "no"]) == 0
    assert "Tell the person once" in capfd.readouterr().out
    assert main(["vault", "run", "shop-admin", "--env", "X", *show]) == 3
    assert "has to be given anew" in capfd.readouterr().err
    be(monkeypatch, thread="another")
    assert main(["vault", "worked", "shop-admin", "yes"]) == 3
    assert "has not given it to a command" in capfd.readouterr().err
    be(monkeypatch)
    assert main(["vault", "give", "shop-admin", "--file", f"password={file}"]) == 0
    assert "has a new value" in capfd.readouterr().out
    assert main(["vault", "run", "shop-admin", "--env", "X"]) == 3
    assert "Say which command" in capfd.readouterr().err
    assert main(["vault", "take-out", "shop-admin"]) == 0
    assert main(["vault", "run", "shop-admin", "--env", "X", "--", "true"]) == 3
    assert "ask the person once" in " ".join(capfd.readouterr().err.split())
    assert main(["vault"]) == 0
    assert "The vault is empty." in capfd.readouterr().out


def test_every_command_is_carried_out_and_every_refusal_has_words() -> None:
    from harness_cli.vault import SAYS, _do, parser  # pyright: ignore[reportPrivateUsage]  # fmt: skip

    asks = [line for line in inspect.getsource(_do).splitlines() if "args.do" in line]
    known = next(one.choices for one in parser()._actions if one.dest == "do")
    assert known and {*known} == {*re.findall(r'"([a-z-]+)"', "".join(asks))}
    folder = Path(str(vault.__file__)).parent
    source = "".join(one.read_text() for one in folder.glob("vault*.py"))
    codes = {f"vault_{code}" for code in re.findall(r'\bno\(\s*"(\w+)"', source)}
    codes |= set(re.findall(r'"(vault_\w+)"', source))
    assert len(codes) > 20 and not codes - SAYS.keys() - {"vault_"}


# ---- Where a password may be typed ------------------------------------------------------------------------------------

SHOP, COMPANY = "https://shop.example/login", "https://login.company.example"


def stands(conf: paths.HarnessPaths, name: str = "shop-admin") -> tuple[tuple[str, ...], bool, str]:  # fmt: skip
    with vault.using(conf, name, what="look") as entry:
        assert entry.page == (entry.pages[0] if entry.pages else "")
        return entry.pages, entry.trusts, entry.version


@pytest.mark.parametrize(
    ("said", "kept"),
    [
        ("https://Shop.Example:443/Login?a=B#c", "https://shop.example/Login?a=B#c"),
        ("https://shop.example:8443", "https://shop.example:8443"),
        ("http://localhost:3000/in", "http://localhost:3000/in"),
        ("http://[::1]:80/in", "http://[::1]/in"),
        ("https://b\u00fccher.example/in", "https://xn--bcher-kva.example/in"),
        # A letter of another alphabet that looks like an o, and one that small letters keep apart from ss.
        ("https://sh\u043ep.example", "https://xn--shp-ted.example"),
        ("https://stra\u00dfe.example", "https://xn--strae-oqa.example"),
    ],
)
def test_a_page_is_kept_as_a_browser_names_it(said: str, kept: str) -> None:
    assert vault_list.checked_page(said) == kept
    assert vault_list.checked_page(kept) == kept


@pytest.mark.parametrize(
    "page",
    [
        "https://$(id).evil.example",
        "https://$(id)\u00e9.evil.example",
        "https://evil.example\\.shop.example/",
        "https://shop.example\\@evil.example/",
        "https://shop.example@evil.example/",
        "https://*.example",
        "https://a..example",
        "https://.example",
        "https://",
        "https:shop.example",
        "https://[::1%25eth0]/",
        "https://[::zz]/",
        "https://shop.example:0/",
        "https://shop.example:99999/",
        "https://shop.example/\u2028x",
        "http://shop.example/",
        "ftp://shop.example/",
        "//shop.example/login",
    ],
)
def test_an_address_that_is_none_is_refused(
    conf: paths.HarnessPaths, page: str
) -> None:
    with refused("vault_page"):
        give(conf, page=page)
    give(conf)
    with refused("vault_page"):
        vault.site(conf, "shop-admin", add=page, person=True)
    assert stands(conf)[0] == ()


def test_only_a_person_adds_an_address_or_lets_a_site_remember(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf, page=SHOP)
    wider: list[dict[str, Any]] = [{"add": COMPANY}, {"trusts": True}]
    for more in wider:
        with refused("vault_only_a_person"):
            vault.site(conf, "shop-admin", **more)
    one = stands(conf)[2]
    assert stands(conf) == ((SHOP,), False, one)
    # On a card, and then at a terminal.
    vault.site(conf, "shop-admin", add=COMPANY + "/a/path?x=1", person=True)
    be(monkeypatch, agent="shell")
    now = vault.site(conf, "shop-admin", trusts=True)
    be(monkeypatch)
    assert now == ((SHOP, COMPANY), True, one)
    assert vault.site(conf, "shop-admin") == now
    assert vault.site(conf, "shop-admin", add=COMPANY, trusts=True) == now
    # A new password keeps both, and neither makes another version of it.
    give(conf, fields=typed("Second-Invented-2"))
    assert stands(conf)[:2] == ((SHOP, COMPANY), True) and stands(conf)[2] != one
    vault.back(conf, "shop-admin")
    assert stands(conf) == ((SHOP, COMPANY), True, one)
    [row] = vault.entries(conf)
    assert (row["pages"], row["trusts"]) == ([SHOP, COMPANY], True)
    # Whoever may use it can narrow it, and what was the second address is the first then.
    vault.site(conf, "shop-admin", remove=SHOP, trusts=False)
    assert stands(conf) == ((COMPANY,), False, one)
    with refused("vault_only_page"):
        vault.site(conf, "shop-admin", remove=COMPANY)
    with refused("vault_page_not_there"):
        vault.site(conf, "shop-admin", remove=SHOP)


def test_an_address_that_was_taken_away_does_not_come_back_with_an_older_password(
    conf: paths.HarnessPaths,
) -> None:
    give(conf, page=SHOP)
    give(conf, fields=typed("Second-Invented-2"))
    vault.site(conf, "shop-admin", add=COMPANY, person=True)
    vault.site(conf, "shop-admin", remove=SHOP)
    vault.back(conf, "shop-admin")
    assert stands(conf)[:2] == ((COMPANY,), False)


@pytest.mark.parametrize(
    ("says", "same"),
    [
        ({"what": "other words"}, True),
        ({"page": SHOP + "/other"}, True),
        ({"to": "post"}, True),
        ({"texts": {"user": "cloud@example.org", "tenant": "north"}}, True),
        # The same password, and the account of somebody else.
        ({"texts": {"user": "clerk"}}, False),
        ({"to": "post", "texts": {"user": "clerk"}}, False),
    ],
)
def test_whoever_says_what_it_is_has_given_nothing_new(
    conf: paths.HarnessPaths, says: dict[str, Any], same: bool
) -> None:
    give(conf, page=SHOP)
    before = vault.site(conf, "shop-admin").version
    more: dict[str, Any] = {"to": "shop-admin"} | says
    vault.sort(conf, "shop-admin", **more)
    name = more["to"]
    now = vault.site(conf, name).version
    assert (now == before) == same and len(now) == len(before) == 24
    with vault.using(conf, name, what="look") as entry:
        assert entry.fields["password"] == VALUE and entry.version == now
    # And a new password is always another one.
    vault.give(conf, name, fields={"password": f"{VALUE}2"})
    assert vault.site(conf, name).version != now


def test_an_agent_cannot_lead_a_password_to_another_site(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    evil = "https://evil.example"
    give(conf, page=SHOP)
    for page in (evil, "", SHOP.replace("https://", "https://x."), SHOP.replace(".example", ".example:444")):  # fmt: skip
        with refused("vault_only_a_person"):
            vault.sort(conf, "shop-admin", "shop-admin", page=page)
        with refused("vault_only_a_person"):
            vault.sort(conf, "shop-admin", "other", page=page)
        with refused("vault_only_a_person"):
            give(conf, page=page)
    # Not by a detour either: under a name of its own, with an address or without.
    give(conf, "mine", page=evil, fields=typed("Third-Invented-3"))
    give(conf, "bare", fields=typed("Fourth-Invented-4"))
    with refused("vault_only_a_person"):
        vault.sort(conf, "shop-admin", "mine")
    with refused("vault_only_a_person"):
        vault.sort(conf, "shop-admin", "bare", page=evil)
    assert stands(conf)[:2] == ((SHOP,), False)
    # Nor under one for which a person has allowed more than for this one.
    for more in ({"add": evil}, {"trusts": True}):
        give(conf, "trap", page=SHOP, fields=typed("Fifth-Invented-5"))
        vault.site(conf, "trap", person=True, **more)  # pyright: ignore[reportArgumentType]
        with refused("vault_only_a_person"):
            vault.sort(conf, "shop-admin", "trap")
        vault.take_out(conf, "trap")
    # And a key of this project never comes under a name that is open to all.
    give(
        conf,
        "key",
        kind="service-key",
        shown=[],
        fields={"key": typed("Sixth-Invented-6")["password"]},
    )
    give(
        conf, "open", shown=[], fields={"key": typed("Seventh-Invented-7")["password"]}
    )
    with refused("vault_loosened"):
        vault.sort(conf, "key", "open")
    # Another path of the same site is no other address, and what has none yet gets its first one.
    vault.sort(conf, "shop-admin", "shop-admin", page="https://shop.example/sign-in")
    vault.sort(conf, "shop-admin", "bare")
    assert stands(conf, "bare")[0] == ("https://shop.example/sign-in",)
    be(monkeypatch, agent="shell")
    vault.sort(conf, "bare", "bare", page=evil)
    assert stands(conf, "bare")[0] == (evil,)


def test_what_a_person_allowed_goes_with_the_name_and_ends_with_it(
    conf: paths.HarnessPaths,
) -> None:
    give(conf, page=SHOP)
    vault.site(conf, "shop-admin", add=COMPANY, trusts=True, person=True)
    vault.sort(conf, "shop-admin", "shop-boss")
    assert stands(conf, "shop-boss")[:2] == ((SHOP, COMPANY), True)
    # A card with the second address, sorted under the name: what was said of the name counts, and not of the card.
    card = {"label": "from card", "what": "x", "shown": ["user"]}
    vault.take(conf, **card, page=COMPANY + "/in", fields=typed("Second-Invented-2"))  # pyright: ignore[reportArgumentType]
    vault.sort(conf, "from-card", "shop-boss")
    assert stands(conf, "shop-boss")[:2] == ((SHOP, COMPANY), True)
    vault.take_out(conf, "shop-boss")
    give(conf, "shop-boss", page=SHOP)
    give(conf, page=SHOP)
    assert stands(conf, "shop-boss")[:2] == stands(conf)[:2] == ((SHOP,), False)


def test_a_name_for_another_site_is_nothing_that_may_go_on(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = give(conf, page=SHOP)
    path = give(conf, page="https://shop.example/sign-in", fields=typed("Second-Invented-2"))  # fmt: skip
    be(monkeypatch, agent="shell")
    other = give(conf, page=COMPANY, fields=typed("Third-Invented-3"))
    assert [one["closes"] for one in (first, path, other)] == [False, False, True]


def test_a_card_for_a_name_that_is_there_can_let_its_site_remember(
    conf: paths.HarnessPaths,
) -> None:
    give(conf, page=SHOP)
    vault.site(conf, "shop-admin", add=COMPANY, person=True)
    card: dict[str, Any] = {"label": "from card", "what": "x", "shown": ["user"]}
    card |= {"page": SHOP, "trusts": True, "fields": typed("Second-Invented-2")}
    got = vault.take(conf, **card)
    # What a person had allowed before stays.
    assert (got["name"], got["state"]) == ("shop-admin", "renewed")
    assert stands(conf)[:2] == ((SHOP, COMPANY), True)


def test_the_commands_for_a_site(
    conf: paths.HarnessPaths,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    give(conf, page=SHOP)
    page = ["vault", "page", "shop-admin", "https://l\u00f6gin.example/x"]
    trust = ["vault", "trust", "shop-admin", "yes"]
    kept = "https://xn--lgin-5qa.example"
    # An agent gets the card, with the address as it is kept.
    for command, words in ((page, kept), (trust, "without a code")):
        assert main(command) == 3
        card = json.loads(capfd.readouterr().out.splitlines()[-1])
        assert words in card["reason"].splitlines()[0] and card["delivery"] == "file"
    assert stands(conf)[:2] == ((SHOP,), False)
    be(monkeypatch, agent="shell")
    # Without a terminal nobody has read it.
    assert main(page) == 3
    assert "Only a person" in capfd.readouterr().err
    asked: list[str] = []

    def says(word: str) -> None:
        def typed_(text: str) -> str:
            asked.append(text)
            return word

        monkeypatch.setattr("builtins.input", typed_)

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    says("no")
    assert main(page) == main(trust) == 3
    assert stands(conf)[:2] == ((SHOP,), False)
    says("Yes ")
    assert main(page) == main(trust) == 0
    assert kept in asked[0] and "shop-admin" in asked[0]
    assert stands(conf)[:2] == ((SHOP, kept), True)
    capfd.readouterr()
    be(monkeypatch)
    # What is so already is said and asks nobody, and to narrow it needs nobody either.
    assert main(page) == main(trust) == 0 and len(asked) == 4
    assert main(["vault"]) == 0
    assert f"typed only at {SHOP} and {kept}. The site may remember" in capfd.readouterr().out  # fmt: skip
    assert main([*page, "--remove"]) == main([*trust[:-1], "no"]) == 0
    assert stands(conf)[:2] == ((SHOP,), False)
    assert main([*page, "--remove"]) == 3
    assert "no such address" in capfd.readouterr().err
