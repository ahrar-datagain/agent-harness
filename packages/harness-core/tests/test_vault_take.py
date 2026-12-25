"""What a person types into a card or a message goes into the vault by itself. All values are invented."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from harness_cli import main
from harness_core import actor, creds, paths, vault, vault_take, waiting
from harness_core.errors import HarnessError

VALUE = "Kite-Invented-77"
AT = "2026-12-25T04:00:00.000Z"


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    (tmp_path / "t3/userdata/secrets/files").mkdir(parents=True)
    (tmp_path / "shop").mkdir()
    monkeypatch.chdir(tmp_path / "shop")
    for key in actor.AGENT_ENVIRONMENT:
        if key != "T3CODE_HOME":
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("T3CODE_THREAD_ID", "alpha")
    return paths.resolve()


@pytest.fixture(autouse=True)
def ended() -> Any:
    yield
    for child in vault_take._running:  # pyright: ignore[reportPrivateUsage]
        child.wait(20)
        if child.stdout:
            child.stdout.close()
    vault_take._running.clear()  # pyright: ignore[reportPrivateUsage]


def file(name: str, value: str) -> str:
    at = paths.t3_home() / "userdata/secrets/files" / name
    at.write_text(value)
    return str(at)


def ask(answer: dict[str, Any], **asked: Any) -> str:
    asked = {"label": "Key of the mail service", "reason": "To send mail"} | asked
    return vault_take.card(asked, answer, os.getcwd())


def one(value: str = VALUE, **asked: Any) -> str:
    return ask({"status": "saved", "file": file("a1", value)}, **asked)


def settings(conf: paths.HarnessPaths, text: str) -> None:
    conf.ensure_config_dir(conf.vault_toml.parent)
    conf.vault_toml.write_text(text)


def test_a_card_goes_into_the_vault_and_is_used_by_name(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str]
) -> None:
    said = one()
    assert 'in the vault as "key-of-the-mail-service"' in said and VALUE not in said
    [row] = vault.entries(conf)
    assert (row["kind"], row["what"], row["projects"], row["chat"]) == (
        "unsorted",
        "To send mail",
        ["shop"],
        0,
    )
    # The file is T3's, and a command that runs with it goes on.
    assert (paths.t3_home() / "userdata/secrets/files/a1").exists()
    code = "import os; print(os.environ['K'] == 'Kite-' + 'Invented-77')"
    run = ["vault", "run", row["name"], "--env", "K", "--", sys.executable, "-c", code]
    assert main(run) == 0 and capfd.readouterr().out == "True\n"
    assert "had this already" in one()
    assert len(vault.entries(conf)) == 1


def test_what_an_agent_passes_on_from_a_message_goes_the_same_way(
    conf: paths.HarnessPaths,
) -> None:
    def passed_on() -> str:
        return ask({"status": "saved", "file": file("a1", VALUE)}, value=VALUE)

    said = passed_on()
    assert 'in the vault as "key-of-the-mail-service"' in said and VALUE not in said
    assert "it still stands in that message" in said
    assert vault.entries(conf)[0]["chat"]
    # What is known already was said once, and a card stands in no message.
    assert "still stands" not in passed_on()
    assert "still stands" not in one("Second-Invented-2", label="Key of the map")


def test_a_card_with_fields_keeps_what_may_be_read_apart(
    conf: paths.HarnessPaths,
) -> None:
    def signs(password: str, user: str = "cloud@example.org") -> str:
        files = {"E-Mail": file("a", user), "password": file("b", password)}
        shape = [{"name": "E-Mail", "secret": False}, {"name": "password"}]
        page = "https://shop.example/login"
        return ask({"status": "saved", "files": files}, fields=shape, url=page)

    signs(VALUE)
    [row] = vault.entries(conf)
    assert row["fields"] == {"e-mail": False, "password": True}
    assert row["page"] == "https://shop.example/login"
    assert vault.read(conf, row["name"]) == {"e-mail": "cloud@example.org"}
    # The same account on the same page with another password is a new value of the same entry, another account is not.
    assert "has this value now" in signs("Second-Invented-2")
    assert "in the vault as" in signs("Third-Invented-3", "other@example.org")
    assert [(one["name"], one["n"]) for one in vault.entries(conf)] == [
        ("key-of-the-mail-service", 2),
        ("key-of-the-mail-service-2", 1),
    ]


def test_two_accounts_with_one_password_stay_two(conf: paths.HarnessPaths) -> None:
    def signs(user: str, *more: str) -> str:
        files = {"user": file("a", user), "password": file("b", VALUE)}
        shape = [{"name": "user", "secret": False}, {"name": "password"}]
        return ask({"status": "saved", "files": files}, fields=shape)

    signs("admin@example.org")
    assert 'in the vault as "key-of-the-mail-service-2"' in signs("clerk@example.org")
    assert 'already, as "key-of-the-mail-service-2"' in signs("clerk@example.org")
    users = [vault.read(conf, row["name"])["user"] for row in vault.entries(conf)]
    assert users == ["admin@example.org", "clerk@example.org"]
    # The password alone says nothing against either of them.
    assert "had this already" in one()


def test_two_keys_under_one_label_stay_two_until_one_is_broken(
    conf: paths.HarnessPaths,
) -> None:
    one()
    assert '"key-of-the-mail-service-2"' in one("Second-Invented-2")
    with vault.using(conf, "key-of-the-mail-service", what="send") as entry:
        entry.worked(False)
    assert "did not work there" in one()
    assert "has this value now" in one("Third-Invented-3")
    with vault.using(conf, "key-of-the-mail-service", what="send") as entry:
        assert entry.fields["value"] == "Third-Invented-3"
    with vault.using(conf, "key-of-the-mail-service-2", what="send") as entry:
        assert entry.fields["value"] == "Second-Invented-2"


@pytest.mark.parametrize(
    "asked",
    [
        {"label": "One-time code"},
        {"label": "Sign-in code from your phone"},
        {"reason": "It is used only once and never stored."},
        {"label": "2FA for the site"},
    ],
)
def test_what_passes_or_is_promised_to_go_is_not_kept(
    conf: paths.HarnessPaths, asked: dict[str, str]
) -> None:
    assert "not put into the vault" in one(**asked)
    assert vault.entries(conf) == []


@pytest.mark.parametrize("answer", [{"status": "declined"}, {"status": "saved", "secretRef": "x"}])  # fmt: skip
def test_a_card_without_a_file_is_no_matter_of_the_vault(
    conf: paths.HarnessPaths, answer: dict[str, Any]
) -> None:
    assert ask(answer) == ""
    assert not vault_take._running  # pyright: ignore[reportPrivateUsage]


def test_nothing_but_t3s_own_files_is_read(
    conf: paths.HarnessPaths, tmp_path: Path
) -> None:
    (tmp_path / "private").write_text(VALUE)
    link = Path(file("x", "")).with_name("link")
    link.symlink_to(tmp_path / "private")
    for path in (tmp_path / "private", link):
        assert ask({"status": "saved", "file": str(path)}) == ""
    assert vault.entries(conf) == []


def test_whoever_gets_no_value_loses_the_file_of_its_card_and_others_do_not(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = paths.t3_home() / "userdata/secrets/files/a1"
    monkeypatch.delenv("CLAUDECODE")
    monkeypatch.setenv("CODEX_THREAD_ID", "x")
    said = one()
    assert "codex may not use it" in said and at.exists()
    settings(conf, "never = ['codex']")
    said = one("Second-Invented-2")
    assert "is to get no value" in said and not at.exists()
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.setenv("CLAUDECODE", "1")
    assert len(vault.entries(conf)) == 2


def test_who_does_not_want_it_gets_nothing_by_itself(
    conf: paths.HarnessPaths,
) -> None:
    settings(conf, "take = []")
    assert one() == ""
    assert vault_take.typed(conf, "alpha", AT, f"the password is {VALUE}") == ""
    assert vault.entries(conf) == []


def told(conf: paths.HarnessPaths) -> str:
    """What the thread hears at its next step."""
    kept = conf.state / "agents" / "waiting"
    until = time.monotonic() + 20
    while time.monotonic() < until:
        at = waiting._file(conf.state, "alpha", "json")  # pyright: ignore[reportPrivateUsage]
        if at and at.exists() and (notes := json.loads(at.read_text()).get("notes")):
            return "\n".join(notes)
        time.sleep(0.05)
    raise AssertionError(kept)


def test_a_password_in_a_message_goes_into_the_vault_beside_the_step(
    conf: paths.HarnessPaths,
) -> None:
    before = time.monotonic()
    line = vault_take.typed(conf, "alpha", AT, f"Sure, the password is {VALUE}")
    assert time.monotonic() - before < 0.5
    assert "goes into the vault now" in line and VALUE not in line
    said = told(conf)
    assert '"chat-password"' in said and "still stands" in said and VALUE not in said
    assert vault.typed_names(conf, "alpha", AT) == ["chat-password"]
    assert vault.typed_names(conf, "alpha", "another time") == []
    [row] = vault.entries(conf)
    assert (row["kind"], row["chat"], row["thread"]) == ("unsorted", 1, "alpha")
    for path in (one for one in conf.state.rglob("*") if one.is_file()):
        assert VALUE.encode() not in path.read_bytes(), path


@pytest.mark.parametrize(
    ("text", "hint"),
    [
        ("the token is expired, and the password is wrong", False),
        ("api key is re_9XkQ2mVb_7HsLp4" + "TtWq8ZrNc3JdYf6Ga", True),
        ("nothing at all", False),
    ],
)
def test_a_guess_is_not_kept(conf: paths.HarnessPaths, text: str, hint: bool) -> None:
    assert ("may hold" in vault_take.typed(conf, "alpha", AT, text)) == hint
    assert not vault_take._running  # pyright: ignore[reportPrivateUsage]


def test_a_message_never_disturbs_the_step(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings(conf, "users = 5")
    assert vault_take.typed(conf, "alpha", AT, f"the password is {VALUE}") == ""
    assert one() == ""
    settings(conf, "")
    monkeypatch.setattr(sys, "executable", "/nowhere")
    assert vault_take.typed(conf, "alpha", AT, f"the password is {VALUE}") == ""


def test_what_came_in_gets_its_name_and_kind(
    conf: paths.HarnessPaths, capfd: pytest.CaptureFixture[str]
) -> None:
    vault_take.typed(conf, "alpha", AT, f"the password is {VALUE}")
    told(conf)
    sort = ["vault", "sort", "chat-password", "shop-admin", "--kind", "test-account", "--for", "the test shop"]  # fmt: skip
    assert main([*sort, "--field", "password", "--text", "user=cloud", "--page", "https://shop.example"]) == 0  # fmt: skip
    [row] = vault.entries(conf)
    assert (row["name"], row["kind"], row["what"]) == ("shop-admin", "test-account", "the test shop")  # fmt: skip
    assert row["fields"] == {"password": True, "user": False} and row["chat"]
    assert not [one for one in creds.list_all(conf)["credentials"] if "chat-" in one["name"]]  # fmt: skip
    # A new password for it, typed later, goes under the same name and leaves the rest as it was.
    vault.take(conf, "chat password", what="x", fields={"value": "Second-Invented-2"})
    assert main(["vault", "sort", "chat-password", "shop-admin", "--field", "password"]) == 0  # fmt: skip
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields.pop("password") == "Second-Invented-2"
        assert entry.fields == {"user": "cloud"}
        assert entry.page == "https://shop.example"
    assert len(vault.entries(conf)) == 1
    assert "is shop-admin now" in capfd.readouterr().out


@pytest.fixture
def there(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Another machine that keeps the vault. With `off` in its folder it is silent, and `says` is answered as it stands."""
    there = tmp_path / "there"
    there.mkdir()
    fake = tmp_path / "bin/ssh"
    fake.parent.mkdir()
    src = ":".join(p for p in sys.path if p)
    code = "from harness_core import vault; vault.answer()"
    fake.write_text(f"#!/bin/sh\n[ -e {there}/off ] && exit 255\n[ -e {there}/says ] && exec cat {there}/says\ncd / && XDG_CONFIG_HOME={there}/config XDG_STATE_HOME={there}/state PYTHONPATH={src} exec {sys.executable} -B -c '{code}'\n")  # fmt: skip
    fake.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    settings(conf, "keeper = 'keeper'\n")
    conf.host_toml.write_text("[machines.keeper]\nssh = 'k'\nfolder = '~/x'\npython = 'p'\nuv = 'u'\ncheckouts = []\n")  # fmt: skip
    return there


def test_what_the_keeper_cannot_take_now_stays_here(
    conf: paths.HarnessPaths,
    there: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    (there / "off").touch()
    assert "sealed on this machine" in one()
    assert "sealed on this machine" in one("Second-Invented-2", label="Key of the map")
    (there / "off").unlink()
    # Its disk is full, or its list is locked. That says nothing against what a person has typed.
    (there / "says").write_text('{"no": "vault_not_understood"}\n')
    with pytest.raises(HarnessError, match="vault_not_understood"):
        vault.entries(conf)
    assert len(creds.list_all(conf)["credentials"]) == 2
    assert vault.held(conf) == ["vault_not_understood"] * 2
    (there / "says").unlink()
    assert main(["vault"]) == 0
    assert capfd.readouterr().out.count("Typed by a person here, and not in the") == 2
    # Not at every step, because each try is a way to another machine and back.
    assert vault.entries(conf) == []
    late = time.time() + 3700
    monkeypatch.setattr("harness_core.vault.time.time", lambda: late)
    names = [row["name"] for row in vault.entries(conf)]
    assert names == ["key-of-the-mail-service", "key-of-the-map"]
    assert vault.held(conf) == []
    assert creds.list_all(conf)["credentials"] == []


def test_what_is_typed_while_the_keeper_is_silent_waits_sealed(
    conf: paths.HarnessPaths, there: Path
) -> None:
    (there / "off").touch()
    said = one()
    assert "sealed on this machine" in said
    done = vault.take(conf, "chat password", what="x", fields={"value": "Second-Invented-2"}, at=AT)  # fmt: skip
    assert done == {"name": "", "state": "later"}
    for path in (one for one in conf.state.rglob("*") if one.is_file()):
        assert VALUE.encode() not in path.read_bytes(), path
    (there / "off").unlink()
    names = [row["name"] for row in vault.entries(conf)]
    assert names == ["chat-password", "key-of-the-mail-service"]
    assert vault.typed_names(conf, "alpha", AT) == ["chat-password"]
    assert creds.list_all(conf)["credentials"] == []


def _through(shape: str, asked: dict[str, Any], got: dict[str, Any]) -> dict[str, Any]:
    """How each provider hands a call and its answer to the hook."""
    text = [{"type": "text", "text": json.dumps(got)}]
    if shape == "claude":
        return {"tool_name": "mcp__t3-code__request_secret", "tool_input": asked, "tool_response": json.dumps(got)}  # fmt: skip
    if shape == "claude, unloaded":
        call = {"name": "request_secret", "arguments": asked}
        return {"tool_name": "mcp__t3-code__tool_call", "tool_input": call, "tool_response": text}  # fmt: skip
    if shape == "codex":
        return {"tool_name": "mcp__t3_code__request_secret", "tool_input": asked, "tool_response": {"content": text}}  # fmt: skip
    return {"toolCall": {"name": "t3-code_request_secret", "args": asked}, "result": {"content": text}}  # fmt: skip


@pytest.mark.parametrize("shape", ["claude", "claude, unloaded", "codex", "antigravity"])  # fmt: skip
def test_the_hook_of_each_provider_brings_a_card_in(
    conf: paths.HarnessPaths, shape: str
) -> None:
    asked = {"label": "Mail key", "reason": "To send mail", "delivery": "file"}
    payload = _through(shape, asked, {"status": "saved", "file": file("a1", VALUE)})
    payload["cwd"] = os.getcwd()
    code = "from harness_core.waiting import hook; hook()"
    argv = [sys.executable, "-B", "-c", code, "x", "PostToolUse", str(conf.state / "agents")]  # fmt: skip
    # What `review_hooks` puts before these is one more.
    argv += ["acp"] * (shape == "antigravity")
    done = subprocess.run(
        argv,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
        env=os.environ | {"PYTHONPATH": ":".join(p for p in sys.path if p)},
    )
    assert (done.returncode, VALUE in done.stdout + done.stderr) == (0, False)
    [row] = vault.entries(conf)
    assert (row["name"], row["projects"]) == ("mail-key", ["shop"])
    if shape == "antigravity":
        assert done.stdout.strip() == "{}" and '"mail-key"' in told(conf)
    else:
        assert 'mail-key' in done.stdout  # fmt: skip
