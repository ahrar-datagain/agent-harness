"""What a person gives once is used by its name, by whoever may, and is never shown."""

import base64
import html
import json
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from harness_cli import main
from harness_core import actor, creds, files, host, masked, paths, vault
from harness_core.errors import HarnessError

VALUE = "Invented+Pass/77 é!"
ME = vault.Who("claude", "thread-1", "one", "shop")


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    be(monkeypatch)
    return paths.resolve()


def be(monkeypatch: pytest.MonkeyPatch, **who: str) -> None:
    def me(conf: paths.HarnessPaths) -> vault.Who:
        return ME._replace(**who)

    monkeypatch.setattr(vault, "who", me)


def settings(conf: paths.HarnessPaths, text: str) -> None:
    conf.ensure_config_dir(conf.host_toml.parent)
    conf.host_toml.write_text(text)


def typed(password: str) -> dict[str, str]:
    return {"user": "cloud@example.org", "password": password}


def give(conf: paths.HarnessPaths, name: str = "shop-admin", **more: Any) -> None:
    said: dict[str, Any] = {
        "kind": "test-account",
        "what": "the shop's test site",
        "fields": typed(VALUE),
        "shown": ["user"],
    }
    vault.give(conf, name, **said | more)


def lies(conf: paths.HarnessPaths) -> list[str]:
    """What the store of this machine holds, without the key for the marks."""
    names = [one["name"] for one in creds.list_all(conf)["credentials"]]
    return [name for name in names if name != "vault:marks:0"]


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
    every = [*conf.state.rglob("*"), *conf.keys_dir.parent.rglob("*")]
    for file in (one for one in every if one.is_file()):
        assert VALUE.encode() not in file.read_bytes(), file
        assert file.stat().st_mode & 0o077 == 0, file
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


def test_a_mask_holds_back_only_what_can_still_be_the_value() -> None:
    mask = masked.Mask(["abcab", "abcabXYZ"])
    assert mask.feed(b"one two") == b"one two"
    assert mask.feed(b" abc") == b" "
    # It is the shorter value already, and can become the longer one.
    assert mask.feed(b"ab") == b""
    assert mask.feed(b"XYZ!") == masked.NOTE + b"!"
    assert mask.feed(b"abcab") == b""
    assert mask.end() == masked.NOTE
    assert masked.Mask([]).feed(b"as it is") == b"as it is"


def test_a_whole_answer_of_a_site_is_cleaned() -> None:
    value = 'a<b&"c"-Invented'
    page = f"<p>{html.escape(value)}</p> you typed {value}, {json.dumps(value)}"
    said = masked.clean(page, [value])
    assert said.count("[vault value removed]") == 3 and "Invented" not in said
    assert masked.clean("nothing of it", [value]) == "nothing of it"


def test_a_key_of_many_lines_is_masked_line_by_line() -> None:
    key = "-----BEGIN X-----\n" + "\n".join("AbC9" * 12 for _ in range(3)) + "\n-----END X-----\n"  # fmt: skip
    mask = masked.Mask([key])
    said = mask.feed(b"  | " + b"AbC9" * 12 + b"\n") + mask.end()
    assert b"AbC9" not in said


def test_who_may_and_for_which_project(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    give(conf, "mail-key", kind="service-key", fields={"key": VALUE}, shown=[])
    be(monkeypatch, project="other")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields["password"] == VALUE and VALUE not in repr(entry)
    with refused("vault_other_project"), vault.using(conf, "mail-key", what="look"):
        pass
    be(monkeypatch, agent="codex")
    for what in (vault.entries, vault.uses):
        with refused("vault_not_for_you"):
            what(conf)
    with refused("vault_not_for_you"), vault.using(conf, "shop-admin", what="look"):
        pass
    settings(conf, '[vault]\nusers = ["codex"]\n')
    assert len(vault.entries(conf)) == 2
    be(monkeypatch)
    with refused("vault_not_for_you"):
        vault.entries(conf)


def test_a_wrong_password_is_tried_once_and_the_next_one_works(
    conf: paths.HarnessPaths,
) -> None:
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
    assert vault.entries(conf)[0]["broken_at"]
    assert [row["worked"] for row in vault.uses(conf, "shop-admin")] == [0, 0]
    give(conf)
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        entry.worked(True)
    assert vault.entries(conf)[0]["worked_at"]


def test_the_older_value_stays_for_a_week(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = typed("First-Invented-1")
    give(conf, fields=first)
    give(conf)
    vault.back(conf, "shop-admin")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields == first and entry.version == 1
    with refused("vault_no_older"):
        vault.back(conf, "shop-admin")
    give(conf, fields=typed("Third-Invented-3"))
    assert len(lies(conf)) == 3
    later = time.time() + vault.OLDER_S + 5
    monkeypatch.setattr("harness_core.vault.time.time", lambda: later)
    with refused("vault_no_older"):
        vault.back(conf, "shop-admin")
    give(conf, "another")
    assert len(lies(conf)) == 2


def test_taken_out_means_gone(conf: paths.HarnessPaths) -> None:
    give(conf)
    give(conf)
    vault.take_out(conf, "shop-admin")
    assert vault.entries(conf) == []
    assert lies(conf) == []
    assert vault.uses(conf)[0]["what"] == "taken out"
    with refused("vault_unknown"), vault.using(conf, "shop-admin", what="look"):
        pass


def test_a_store_that_lost_the_value_says_so_and_can_be_repaired(
    conf: paths.HarnessPaths,
) -> None:
    give(conf)
    creds.delete(conf, "vault:shop-admin:1")
    with refused("vault_value_lost"), vault.using(conf, "shop-admin", what="look"):
        pass
    give(conf)
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields["password"] == VALUE


def test_it_has_no_end_and_an_older_harness_can_read_that(
    conf: paths.HarnessPaths,
) -> None:
    give(conf)
    rows = creds.list_all(conf)["credentials"]
    assert [row["name"] for row in rows] == ["vault:marks:0", "vault:shop-admin:1"]
    for row in rows:
        assert row["ttl_days"] > 90 * 365 and type(row["ttl_days"]) is int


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
        ("vault_what", {"what": " "}),
        ("vault_value_in_words", {"what": f"the shop, {VALUE}"}),
        ("vault_page", {"page": "http://example.org/login"}),
        ("vault_page", {"page": "https://" + "name:word" + "@example.org"}),
        ("vault_page", {"page": "https://"}),
        ("vault_page", {"page": "javascript:alert(1)"}),
    ],
)
def test_what_is_refused_leaves_nothing(
    conf: paths.HarnessPaths, code: str, more: dict[str, Any]
) -> None:
    with refused(code):
        give(conf, **more)
    assert vault.entries(conf) == []
    assert lies(conf) == []


def test_only_a_person_opens_it_to_more(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    conf: paths.HarnessPaths,
) -> None:
    give(conf, page="https://old.example/login")
    give(conf, page="https://new.example/login", fields=typed("Second-Invented-2"))
    vault.back(conf, "shop-admin")
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.page == "https://old.example/login"
        assert entry.fields["password"] == VALUE


def test_a_late_yes_does_not_bring_back_what_is_broken(
    conf: paths.HarnessPaths,
) -> None:
    give(conf)
    with vault.using(conf, "shop-admin", what="slow") as slow:
        with vault.using(conf, "shop-admin", what="quick") as quick:
            quick.worked(False)
        slow.worked(True)
    with refused("vault_broken"), vault.using(conf, "shop-admin", what="next"):
        pass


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
        assert (me.agent, me.project) == (agent, "shop"), sign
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


def test_what_a_stolen_machine_has_used_is_whole(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("early", "often"):
        give(conf, name)
        for _ in range(4):
            with vault.using(conf, name, what="look"):
                pass
    be(monkeypatch, machine="two")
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
    assert vault.entries(conf)[0]["n"] == 6 and len(vault.uses(conf)) == 6


def test_the_list_costs_the_same_with_a_thousand(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[str] = []
    real = files.open_sqlite

    def counted(path: Path, **more: Any) -> sqlite3.Connection:
        db = real(path, **more)
        db.set_trace_callback(said.append)
        return db

    give(conf)
    monkeypatch.setattr(files, "open_sqlite", counted)
    vault.entries(conf)
    one = len(said)
    with sqlite3.connect(conf.state / "vault" / "vault.sqlite3") as db:
        db.execute("""WITH RECURSIVE k(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM k WHERE i < 999)
            INSERT INTO entries SELECT 'more-' || i, kind, what, projects, 1 FROM k, entries""")  # fmt: skip
        db.execute("""INSERT INTO given(name, n, page, fields, at, agent, thread, machine, chat, mark)
            SELECT e.name, 1, '', g.fields, 1, 'a', 't', 'm', 0, '' FROM entries e, given g WHERE e.name LIKE 'more-%'""")  # fmt: skip
        db.execute("""INSERT INTO uses(ref, name, n, at, agent, thread, machine, project, what)
            SELECT name, name, 1, 1, 'a', 't', 'm', 'p', 'w' FROM entries""")  # fmt: skip
    db.close()
    said.clear()
    assert len(vault.entries(conf)) == 1000 and len(said) == one


@pytest.mark.parametrize(
    "text",
    [
        "vault = 1",
        "[vault]\nkeper = 'x'",
        "[vault]\nkeeper = 'nowhere'",
        "[vault]\nusers = ['cloude']",
        "[vault]\nusers = 'claude'",
    ],
)
def test_a_wrong_setting_opens_nothing(conf: paths.HarnessPaths, text: str) -> None:
    settings(conf, text)
    with refused("vault_settings"):
        vault.entries(conf)


def _keeper(conf: paths.HarnessPaths, tmp_path: Path, script: str) -> None:
    """Another machine, as far as this one can see: a program in place of ssh that gives what `script` does."""
    fake = tmp_path / "bin" / "ssh"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\n{script}\n")
    fake.chmod(0o700)
    row = "[machines.keeper]\nssh = 'k'\nfolder = '~/x'\npython = 'p'\nuv = 'u'\ncheckouts = []\n"
    settings(conf, f"[vault]\nkeeper = 'keeper'\n{row}")


@pytest.fixture
def there(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """The other machine's folder. While it has a file `off`, that machine does not answer."""
    there = tmp_path / "there"
    there.mkdir()
    code = "from harness_core import vault; vault.answer()"
    src = ":".join(p for p in sys.path if p)
    _keeper(conf, tmp_path, f"[ -e {there}/off ] && exit 255; echo 'Welcome!'; cd / && XDG_CONFIG_HOME={there}/config XDG_STATE_HOME={there}/state PYTHONPATH={src} exec {sys.executable} -B -c '{code}'")  # fmt: skip
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    return there


def test_another_machine_keeps_it(
    conf: paths.HarnessPaths, there: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    with vault.using(conf, "shop-admin", what="sign-in") as entry:
        assert entry.fields["password"] == VALUE
        entry.worked(True)
    [row] = vault.entries(conf)
    assert (row["used_on"], row["used_by"], bool(row["worked_at"])) == ("one", "claude", True)  # fmt: skip
    assert not (conf.state / "vault" / "vault.sqlite3").exists()
    assert (there / "state/agent-harness/vault/vault.sqlite3").exists()
    be(monkeypatch, agent="codex")
    with refused("vault_not_for_you"):
        vault.entries(conf)
    be(monkeypatch)
    with refused("vault_unknown"):
        vault.take_out(conf, "nothing")
    vault.take_out(conf, "shop-admin")
    assert vault.entries(conf) == []
    assert lies(conf) == []


def test_a_test_account_goes_on_while_the_keeper_is_silent_and_a_key_does_not(
    conf: paths.HarnessPaths, there: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    give(conf, "mail-key", kind="service-key", fields={"key": VALUE}, shown=[])
    fact = {"kind": "fact", "fields": {"number": "4711"}, "shown": ["number"]}
    give(conf, "customer", **fact)
    for name in ("shop-admin", "mail-key"):
        with vault.using(conf, name, what="before"):
            pass
    vault.read(conf, "customer")
    for file in (one for one in conf.state.rglob("*") if one.is_file()):
        assert VALUE.encode() not in file.read_bytes(), file
    (there / "off").touch()
    with refused("vault_keeper_silent"), vault.using(conf, "mail-key", what="while"):
        pass
    assert vault.read(conf, "customer") == {"number": "4711"}
    with vault.using(conf, "shop-admin", what="while") as entry:
        assert entry.fields["password"] == VALUE and entry.version == 1
        entry.worked(True)
    # Whoever did not get it from the keeper does not get it here either.
    for other in ({"agent": "antigravity"}, {"agent": "codex"}):
        be(monkeypatch, **other)
        with refused("vault_keeper_silent"), vault.using(conf, "shop-admin", what="x"):
            pass
    be(monkeypatch, project="other")
    with refused("vault_keeper_silent"):
        vault.read(conf, "customer")
    be(monkeypatch)
    now = time.time()
    with monkeypatch.context() as patch:
        patch.setattr("harness_core.vault.time.time", lambda: now + 86_401)
        with refused("vault_keeper_silent"), vault.using(conf, "shop-admin", what="x"):
            pass
    assert lies(conf) == ["vault-copy:read:customer"]
    (there / "off").unlink()
    said = vault.uses(conf, "shop-admin")
    assert [(one["what"], one["worked"]) for one in said] == [("while", 1), ("before", None)]  # fmt: skip


def test_what_failed_while_the_keeper_was_silent_is_known_before_the_next_use(
    conf: paths.HarnessPaths, there: Path
) -> None:
    give(conf)
    with vault.using(conf, "shop-admin", what="first") as entry:
        (there / "off").touch()
        entry.worked(False)
    with refused("vault_keeper_silent"), vault.using(conf, "shop-admin", what="x"):
        pass
    (there / "off").unlink()
    with refused("vault_broken"), vault.using(conf, "shop-admin", what="x"):
        pass
    assert [one["worked"] for one in vault.uses(conf)] == [0]
    give(conf)
    # Nothing is told twice, so the new value is not marked for what the older one did.
    with vault.using(conf, "shop-admin", what="second") as entry:
        assert entry.version == 2


def test_what_was_shut_out_meanwhile_leaves_no_copy(
    conf: paths.HarnessPaths, there: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    with vault.using(conf, "shop-admin", what="first"):
        pass
    # Taken out on the keeper itself, which cannot reach the copies.
    state, config = str(there / "state"), str(there / "config")
    with monkeypatch.context() as patch:
        patch.setenv("XDG_STATE_HOME", state)
        patch.setenv("XDG_CONFIG_HOME", config)
        vault.take_out(paths.resolve(), "shop-admin")
    assert len(lies(conf)) == 1
    with refused("vault_unknown"), vault.using(conf, "shop-admin", what="x"):
        pass
    assert lies(conf) == []
    give(conf)
    with vault.using(conf, "shop-admin", what="x") as entry:
        assert entry.version == 2


@pytest.mark.parametrize(
    ("script", "code"),
    [
        ("cat > /dev/null; exit 255", "vault_keeper_silent"),
        ("cat > /dev/null; exit 2", "vault_keeper_old"),
        ("cat > /dev/null; echo '{\"half'", "vault_keeper_silent"),
        ("sleep 9", "vault_keeper_silent"),
    ],
)
def test_a_keeper_that_does_not_answer_is_named(
    conf: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    code: str,
) -> None:
    _keeper(conf, tmp_path, script)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    monkeypatch.setattr(vault, "ANSWER_S", 1.0)
    with refused(code):
        vault.entries(conf)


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


def test_every_refusal_has_words() -> None:
    import re

    from harness_cli.vault import SAYS

    source = Path(str(vault.__file__)).read_text()
    codes = {f"vault_{code}" for code in re.findall(r'_no\(\s*"(\w+)"', source)}
    codes |= set(re.findall(r'"(vault_\w+)"', source))
    assert (
        len(codes) > 20
        and codes - SAYS.keys() - {"vault_"}
        == {
            "vault_keeper_old",
            "vault_keeper_silent",
        }
        - SAYS.keys()
    )


def test_creds_exec_takes_its_options_before_and_behind_the_name(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str]
) -> None:
    creds.put(conf, "old-key", scope="s", label="l", secret_bytes=VALUE.encode(), backend="openssl-sealed")  # fmt: skip
    code = SHOW + "print(base64.b64encode(v.encode()).decode())"
    assert main(["creds", "exec", "old-key", "--env", "X", "--", sys.executable, "-c", "import base64; " + code]) == 0  # fmt: skip
    said = capfd.readouterr().out
    assert "[vault value removed]" in said
    assert base64.b64encode(VALUE.encode()).decode() not in said
    show = SHOW + "print(len(v), sys.argv[1:])"
    python = [sys.executable, "-c", show]
    for typed, seen in (
        (["--env", "X", "old-key", *python, "-n", "--", "f"], "['-n', '--', 'f']"),
        (["--env", "X", "old-key", "--", *python, "a"], "['a']"),
    ):
        assert main(["creds", "exec", *typed]) == 0
        assert capfd.readouterr().out == f"{len(VALUE)} {seen}\n"


def test_the_settings_know_the_part() -> None:
    assert "vault" in host.PARTS
