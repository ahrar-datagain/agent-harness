"""What a person types into a card or a message goes into the vault by itself. All values are invented."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from harness_cli import main
from harness_core import actor, paths, sign_in, vault, vault_list, vault_take, waiting
from harness_core.errors import HarnessError

VALUE = "Kite-Invented-77"
AT = "2026-12-25T04:00:00.000Z"


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, the_vault: Any) -> paths.HarnessPaths:  # fmt: skip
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
    # Many tests at once make a machine slow, and only one of these is about that.
    monkeypatch.setattr(vault_take, "WAIT_S", 30.0)
    conf = paths.resolve()
    the_vault.let_in(conf)
    return conf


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


def ask(answer: dict[str, Any], agent: str = "claude", **asked: Any) -> str:
    asked = {"label": "Key of the mail service", "reason": "To send mail"} | asked
    return vault_take.card(asked, answer, os.getcwd(), agent)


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


def test_what_an_agent_passes_on_from_a_message_goes_the_same_way(conf: paths.HarnessPaths) -> None:  # fmt: skip
    def passed_on() -> str:
        return ask({"status": "saved", "file": file("a1", VALUE)}, value=VALUE)

    said = passed_on()
    assert 'in the vault as "key-of-the-mail-service"' in said and VALUE not in said
    assert "it still stands in that message" in said
    assert vault.entries(conf)[0]["chat"]
    # What is known already was said once, and a card stands in no message.
    assert "still stands" not in passed_on()
    assert "still stands" not in one("Second-Invented-2", label="Key of the map")


def test_a_card_with_fields_keeps_what_may_be_read_apart(conf: paths.HarnessPaths) -> None:  # fmt: skip
    def signs(password: str, user: str = "cloud@example.org") -> str:
        files = {"E-Mail": file("a", user), "password": file("b", password)}
        shape = [{"name": "E-Mail", "secret": False}, {"name": "password"}]
        page = "https://shop.example/login"
        return ask({"status": "saved", "files": files}, fields=shape, url=page)

    signs(VALUE)
    [row] = vault.entries(conf)
    assert row["fields"] == {"e-mail": False, "password": True}
    assert row["pages"] == ["https://shop.example/login"]
    assert vault.read(conf, row["name"]) == {"e-mail": "cloud@example.org"}
    # The same account on the same page with another password is a new value of the same entry, another account is not.
    assert "has this value now" in signs("Second-Invented-2")
    assert "in the vault as" in signs("Third-Invented-3", "other@example.org")
    both = ["key-of-the-mail-service", "key-of-the-mail-service-2"]
    assert [one["name"] for one in vault.entries(conf)] == both


def test_fields_whose_names_come_out_as_one_stay_apart(
    conf: paths.HarnessPaths,
) -> None:
    files = {
        "API Key": file("a", "public-name"),
        "API.Key": file("b", VALUE),
        "API/Key": file("c", "Second-Invented-2"),
        "42": file("d", "Third-Invented-3"),
    }
    shape = [{"name": name, "secret": name != "API Key"} for name in files]
    ask({"status": "saved", "files": files}, fields=shape)
    [row] = vault.entries(conf)
    assert row["kind"] == "unsorted"
    assert vault.read(conf, row["name"]) == {"api-key": "public-name"}
    with vault.using(conf, row["name"], what="look") as entry:
        assert entry.fields == {
            "api-key": "public-name",
            "api-key-2": VALUE,
            "api-key-3": "Second-Invented-2",
            "field-4": "Third-Invented-3",
        }


@pytest.mark.parametrize("end", ["", "\n", "\n\n"])
def test_a_key_of_several_lines_keeps_the_end_of_its_last_one(
    conf: paths.HarnessPaths, tmp_path: Path, end: str
) -> None:
    made = tmp_path / "made"
    make = ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(made)]
    subprocess.run(make, check=True, timeout=20)
    one(made.read_text().rstrip("\n") + end, label="Key of the server")
    # Whatever reads such a key takes it: ssh-keygen says which public one belongs to it.
    code = "import os, subprocess as s; print(s.run(['ssh-keygen', '-y', '-P', '', '-f', os.environ['F']], capture_output=True, text=True).stdout.split()[1] == open(sys.argv[1]).read().split()[1])"  # fmt: skip
    use = ["--file", "F", "--", sys.executable, "-c", f"import sys; {code}", f"{made}.pub"]  # fmt: skip
    assert main(["vault", "run", "key-of-the-server", *use]) == 0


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


def test_one_password_for_two_services_stays_two(conf: paths.HarnessPaths) -> None:
    """Many people have one for all, and what is known of one says nothing of the other."""
    one(label="Password of the test shop", reason="To sign in")
    assert 'in the vault as "password-of-the-mail-box"' in one(label="Password of the mail box")  # fmt: skip
    assert len(names_ := [row["name"] for row in vault.entries(conf)]) == 2, names_
    assert "had this already" in one(label="Password of the mail box")
    # A long key nobody makes up twice.
    one(KEY, label="Key of the map")
    assert 'already, as "key-of-the-map"' in one(KEY, label="The map's API key")
    # And what one has hidden does not come under the name of something that everybody may read.
    files = {"number": file("n", "Number-4711-x")}
    ask({"status": "saved", "files": files}, label="Number", fields=[{"name": "number", "secret": False}])  # fmt: skip
    ask({"status": "saved", "files": files}, label="Number", fields=[{"name": "number"}])  # fmt: skip
    kinds = {row["name"]: row["kind"] for row in vault.entries(conf)}
    assert (kinds["number"], kinds["number-2"]) == ("fact", "unsorted")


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


def test_a_message_says_nothing_of_the_one_before_that_did_not_work(
    conf: paths.HarnessPaths,
) -> None:
    """Nobody has given a name to either of them. The next one can be of another service."""

    def types(value: str, at: str) -> str:
        assert "goes into the vault now" in vault_take.typed(conf, "alpha", at, f"password: {value}")  # fmt: skip
        said = told(conf)
        # It is read once.
        waiting._file(conf.state, "alpha", "json").unlink()  # pyright: ignore
        return said

    types(VALUE, AT)
    with vault.using(conf, "chat-password", what="look") as entry:
        entry.worked(False)
    later = "2026-12-24T09:00:00.000Z"
    assert '"chat-password-2"' in types("Second-Invented-2", later)
    # The very same is still the one that did not work.
    assert '"chat-password"' in types(VALUE, "2026-12-24T10:00:00.000Z")
    assert [row["broken"] for row in vault.entries(conf)] == [True, False]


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


def test_a_card_without_a_file_says_how_it_would_have_been_kept(
    conf: paths.HarnessPaths,
) -> None:
    assert ask({"status": "declined"}) == ""
    ref = {"status": "saved", "secretRef": "x"}
    assert '`delivery: "file"`' in ask(ref)
    assert ask(ref, label="Pairing code") == ""
    settings(conf, "take = ['chat']")
    assert ask(ref) == ""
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
    settings(conf, "users = ['claude']")
    with monkeypatch.context() as patch:
        be_codex(patch)
        said = one(agent="codex")
        assert "codex may not use it" in said and at.exists()
        settings(conf, "never = ['codex']")
        said = one("Second-Invented-2", agent="codex")
        assert "is to get no value" in said and not at.exists()
    assert len(vault.entries(conf)) == 2


@pytest.mark.parametrize(
    ("rules", "value", "asked"),
    [
        ("", VALUE, {"label": "One-time code"}),
        ("", VALUE, {"reason": "The sudo password, used only once"}),
        ("", "abc", {}),
        ("take = []", VALUE, {}),
        ("nobody-knows-it = 1", VALUE, {}),
    ],
)
def test_whoever_gets_no_value_gets_none_from_a_card_that_nobody_keeps(
    conf: paths.HarnessPaths,
    monkeypatch: pytest.MonkeyPatch,
    rules: str,
    value: str,
    asked: dict[str, str],
) -> None:
    """A day that would have come: the fixed rule is that Codex gets no password, and "used only once" was enough for it."""
    settings(conf, f"never = ['codex']\n{rules}\n")
    at = paths.t3_home() / "userdata/secrets/files/a1"
    # Nobody else loses anything.
    one(value, **asked)
    assert at.exists()
    be_codex(monkeypatch)
    said = one(value, agent="codex", **asked)
    assert not at.exists() and value not in said
    assert "codex is to get no value here. Ask your lead" in said


def be_codex(monkeypatch: pytest.MonkeyPatch) -> None:
    """Around a hook of Codex nothing says that it is one, and not in which thread it runs either."""
    monkeypatch.delenv("CLAUDECODE")
    monkeypatch.delenv("T3CODE_THREAD_ID")


def test_the_file_goes_also_while_the_server_is_silent_or_slow(
    conf: paths.HarnessPaths, the_vault: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings(conf, "never = ['codex']\n")
    at = paths.t3_home() / "userdata/secrets/files/a1"
    be_codex(monkeypatch)
    the_vault.off = True
    said = one(agent="codex")
    assert "does not answer" in said and "is to get no value" in said
    assert "file of this card`" not in said and not at.exists()
    the_vault.off, the_vault.slow = False, 0.3
    monkeypatch.setattr(vault_take, "WAIT_S", 0.1)
    said = one("Second-Invented-2", agent="codex", label="Key of the map")
    assert "only once `harness vault` shows it" in said and "ask the person" in said
    assert "at a later step" not in said and not at.exists()
    monkeypatch.setenv("T3CODE_THREAD_ID", "alpha")
    assert "at a later step" in one("Third-Invented-3", label="Key of the sea")
    assert '"key-of-the-sea"' in told(conf)


def test_who_does_not_want_it_gets_nothing_by_itself(
    conf: paths.HarnessPaths,
) -> None:
    settings(conf, "take = []")
    assert one() == ""
    assert vault_take.typed(conf, "alpha", AT, f"the password is {VALUE}") == ""
    assert vault.entries(conf) == []


def names(conf: paths.HarnessPaths, at: str = AT, thread: str = "alpha") -> list[str]:
    found = vault.typed_names(conf, [(thread, at), ("nobody", "ever")])
    assert found.keys() <= {(thread, at)}
    return found.get((thread, at), [])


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
    assert names(conf) == ["chat-password"]
    assert names(conf, "another time") == []
    [row] = vault.entries(conf)
    assert (row["kind"], row["chat"], row["thread"]) == ("unsorted", True, "alpha")
    for path in (one for one in conf.state.rglob("*") if one.is_file()):
        assert VALUE.encode() not in path.read_bytes(), path


def test_a_message_belongs_to_its_thread_whoever_hands_it_over(
    conf: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "docs").mkdir()
    monkeypatch.delenv("T3CODE_THREAD_ID")
    text = f"The user is cloud and the password is {VALUE}, the password: {VALUE}"
    vault_take.typed(conf, "beta", AT, text, str(tmp_path / "docs"))
    for child in vault_take._running:  # pyright: ignore[reportPrivateUsage]
        child.wait(30)
    assert names(conf, thread="beta") == ["chat-password"] and names(conf) == []
    monkeypatch.chdir(tmp_path / "docs")
    [row] = vault.entries(conf)
    assert (row["thread"], row["projects"]) == ("beta", ["docs"])
    with vault.using(conf, "chat-password", what="look") as entry:
        assert entry.fields == {"value": VALUE}


KEY = "A1b2C3d4E5f6" + "G7h8I9j0K1l2M3n4"
OF_GIT = "ghp" + "_a1B2c3D4e5F6" + "g7H8i9J0k1L2m3N4o5P6q7R8"
_LINES = f"{'MIIEvQ' + 'Ab1/' * 14}\n" * 3 + "QqZz12==\n"
PEM = "-----{} PRIVATE KEY-----\n{}-----{} PRIVATE KEY-----".format("BEGIN", _LINES, "END")  # fmt: skip
AT_HOST = f"postgres://app:{VALUE}" + "@db.example.org/x"
AT_HOSTS = f"postgres://app:{VALUE}" + "@db-1.example.org:5432,db-2.example.org:5432/x?target_session_attrs=any"  # fmt: skip


@pytest.mark.parametrize(
    ("text", "values"),
    [
        (f"password: {VALUE}", [VALUE]),
        (f"password={VALUE}\nuser=x", [VALUE]),
        (f"**password:** {VALUE}", [VALUE]),
        (f"password: {VALUE} and the user is cloud", [VALUE]),
        (f"password: {VALUE} (staging)", [VALUE]),
        (f"the password is {VALUE}, the password: {VALUE}", [VALUE]),
        (f"the password is `{VALUE}`.", [VALUE]),
        (f"password: “{VALUE}”", [VALUE]),
        ('password: "purple monkey 7 dish"', ["purple monkey 7 dish"]),
        (f"'password': '{VALUE}',", [VALUE]),
        (f'{{"user": "cloud", "password": "{VALUE}"}}', [VALUE]),
        (f"Password:\n{VALUE}\n", [VALUE]),
        (f"Password:\n```\n{VALUE}\n```\n", [VALUE]),
        (f"| password | {VALUE} |", [VALUE]),
        (f"DB_PASSWORD={VALUE} # staging", [VALUE]),
        ("export DB_PASSWORD='Ki$te77x'", ["Ki$te77x"]),
        # Signs that also stand between a name and its value, or around one, belong to these.
        ("Password:\nKi:te-77x\n", ["Ki:te-77x"]),
        ("password - key=Kite77x9", ["key=Kite77x9"]),
        ("password=Ab12cd34Ef==", ["Ab12cd34Ef=="]),
        ("password: Kite<77>x9", ["Kite<77>x9"]),
        ('{"password":"Kite-77x","user":"cloud"}', ["Kite-77x"]),
        (f"MAIL_API_KEY={KEY}", [KEY]),
        (f'client secret: "{KEY}"', [KEY]),
        (f"Authorization: Bearer {KEY}", [KEY]),
        (f"GITHUB_TOKEN={OF_GIT}", [OF_GIT]),
        (f"({OF_GIT}).", [OF_GIT]),
        (f"here it is\n{PEM}\nand thanks", [PEM]),
        (f"token: {OF_GIT} and password: {VALUE}", [OF_GIT, VALUE]),
        (f"DATABASE_URL={AT_HOST}", [AT_HOST]),
        (f"the database is `{AT_HOST}`, thanks", [AT_HOST]),
        # What goes on behind the quote that ends it, and a word with an apostrophe is no quote.
        ("password: 'Kite-77x', it's the new one", ["Kite-77x"]),
        ('(the password is "Kite-77x").', ["Kite-77x"]),
        ('{"db":{"password":"Kite-77x"},"user":"cloud"}', ["Kite-77x"]),
        ('{password:"Kite-77x",user:"cloud"}', ["Kite-77x"]),
        ("password: 'Kite-77x', user: 'cloud'", ["Kite-77x"]),
        ('{"password":"Kite-77x",' + '"a":"b",' * 400 + '"c":"d"}', ["Kite-77x"]),
        (
            'the password "Kite-77x" is for "staging"; password: “Kite-77x” and “more”',
            ["Kite-77x"],
        ),
        (
            f"DATABASE_URL={AT_HOST}?sslmode=require&connect_timeout=5",
            [f"{AT_HOST}?sslmode=require&connect_timeout=5"],
        ),
        (f"DATABASE_URL={AT_HOSTS}", [AT_HOSTS]),
    ],
)
def test_only_the_value_itself_is_kept_and_not_what_stands_around_it(
    text: str, values: list[str]
) -> None:
    sure, _ = vault_take._sure(text)  # pyright: ignore[reportPrivateUsage]
    assert [*sure] == values


@pytest.mark.parametrize(
    "text",
    [
        # A sign that can end the sentence or the password.
        *(f"the password is Kite-77x{sign}" for sign in (".", ",", "!", "?", "...", "…", ")", "_")),
        "Password: Kite-77x, user is cloud",
        # Something around it that can be a part of it, or that is not closed.
        *(f"password: {a}Kite-77x{b}" for a, b in ("()", "<>", "[]", ("**", "**"), ("```", "```"), ("“", '"'), ("'", ""), ("'", "'s"))),
        "Password:\n(Kite77x)9\n",
        # Another way to write a sign, or to go on.
        "password: Kite'77\"x9", "password: 'Kite''77x'", 'password: "Kite \\"77x"', "password: Kite\\x9y",
        '{\\"password\\": \\"Kite77x\\"}', "password: Kite77x&amp;y", "password: Kite77x<br>user: x",
        "https://shop.example/?user=x&password=Kite%2177x", "https://shop.example/?password=Kite77x&user=x",
        "connect(password=Kite77x)", "export DB_PASSWORD=Ki$te77x", "curl -u 'cloud:Kite77x' https://shop.example",
        "password: =Kite77x", "password==Kite77x", "password: Kite77x\u200b",
        # More than one word.
        "password: xk7d 9fjs k2ls 8dks", "Server=db;Password=Kite77x;User=x", "the password: {Kite}77x9",
        "password: purple monkey dish washer", "password: Kite77 purple monkey", "password: correct horse battery staple",
        # An address with a password, of which not all or too much would be kept.
        f"({AT_HOST})", f"[the database]({AT_HOST})", f"it is {AT_HOST}.", f"jdbc:{AT_HOST}",
        *(f"DATABASE_URL={AT_HOST}{more}" for more in (",host=2", ";x=1", "&amp;x=1", '"extra', "'extra", "`extra", "<br>x", "\\nx")),
        # A quote inside of the password looks like its end.
        *(f'password: "Kite77x"{more}' for more in ('!bar"', '.bar"', ',bar"', '?bar"', ')bar"', ' bar"', '!"bar"', "!bar", ".9", '"')),
        "password: 'Kite77x'!b'9'", "password: “Kite77x”.b”",
        # Something that is only said of one, or beside a word like it.
        "the password is weird", "the password is out-of-date", "login fails on iphone15pro",
        PEM.replace("\n", "\n  "), PEM.replace("\n", "\n> "), PEM.replace("\n", "\\n"), f"{OF_GIT}Zz_9", "-----BEGIN " + "PRIVATE KEY-----\n" + "MIIEvQ" + "Ab1/" * 30,
    ],
)  # fmt: skip
def test_a_value_that_can_be_read_in_two_ways_is_not_kept_and_the_agent_hears_of_it(
    conf: paths.HarnessPaths, text: str
) -> None:
    said = vault_take.typed(conf, "alpha", AT, text)
    assert "may hold a password or key that no rule is sure of" in said
    assert "Kite" not in said and not vault_take._running  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    "text",
    [
        "The 2FA verification code is 482913",
        "My 2FA login code is 482910",
        "one-time password: Kite-7731-x",
        "otp: 482913",
    ],
)
def test_what_passes_is_not_kept_from_a_message_either(
    conf: paths.HarnessPaths, text: str
) -> None:
    assert vault_take.typed(conf, "alpha", AT, text) == ""
    assert not vault_take._running  # pyright: ignore[reportPrivateUsage]


def test_a_password_beside_a_code_is_kept(conf: paths.HarnessPaths) -> None:
    text = f"The security code is 482913, and the password is {VALUE}"
    assert "goes into the vault now" in vault_take.typed(conf, "alpha", AT, text)
    told(conf)
    assert names(conf) == ["chat-password"] and len(vault.entries(conf)) == 1


def test_a_machine_that_has_no_vault_hears_of_none(conf: paths.HarnessPaths) -> None:
    (conf.keys_dir / "vault-server.json").unlink()
    assert one() == "" and not vault_take._running  # pyright: ignore[reportPrivateUsage]
    assert vault_take.typed(conf, "alpha", AT, f"the password is {VALUE}") == ""


def test_what_goes_wrong_is_said(conf: paths.HarnessPaths, the_vault: Any) -> None:
    the_vault.mark = ""
    said = one()
    assert "was not put into the vault (vault_not_set_up)" in said and VALUE not in said
    vault_take.typed(conf, "alpha", AT, f"the password is {VALUE}")
    said = told(conf)
    assert "was not put into the vault" in said and VALUE not in said


@pytest.mark.parametrize(
    ("text", "hint"),
    [
        ("the token is expired, and the password is wrong", False),
        ("api key is re_9XkQ2mVb_7HsLp4" + "TtWq8ZrNc3JdYf6Ga", True),
        ("nothing at all", False),
        ("password: at least 8 signs, with 1 digit", False),
        ("password: required, max 64 characters", False),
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
    assert names(conf) == ["shop-admin"]
    # A new password for it, typed later, goes under the same name and leaves the rest as it was.
    vault.take(conf, "chat password", what="x", fields={"value": "Second-Invented-2"})
    assert main(["vault", "sort", "chat-password", "shop-admin", "--field", "password"]) == 0  # fmt: skip
    with vault.using(conf, "shop-admin", what="look") as entry:
        assert entry.fields.pop("password") == "Second-Invented-2"
        assert entry.fields == {"user": "cloud"}
        assert entry.page == "https://shop.example"
    assert len(vault.entries(conf)) == 1
    assert "is shop-admin now" in capfd.readouterr().out


def test_what_is_typed_while_the_server_is_silent_is_kept_nowhere(
    conf: paths.HarnessPaths, the_vault: Any
) -> None:
    the_vault.off = True
    said = one()
    # Whoever hears that knows how to give it later: T3 has the file of a card for a day.
    assert "NOT in it" in said and "--file FIELD=PATH, with the file of this card" in said  # fmt: skip
    vault_take.typed(conf, "alpha", AT, f"the password is {VALUE}")
    assert "NOT in it" in told(conf)
    for path in (one for one in conf.state.rglob("*") if one.is_file()):
        assert VALUE.encode() not in path.read_bytes(), path
    the_vault.off = False
    assert vault.entries(conf) == [] and names(conf) == []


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


CARD = {"label": "Mail key", "reason": "To send mail", "delivery": "file"}


def _hooked(
    conf: paths.HarnessPaths, shape: str, payload: dict[str, Any], before: str = "pass"
) -> subprocess.CompletedProcess[str]:
    here = os.getcwd()
    # Antigravity says where the thread works, and runs the hook somewhere else.
    payload |= {"workspacePaths": [here]} if shape == "antigravity" else {"cwd": here}
    code = f"from harness_core import waiting; {before}; waiting.hook()"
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
        cwd="/" if shape == "antigravity" else here,
    )
    assert (done.returncode, VALUE in done.stdout + done.stderr) == (0, False)
    return done


@pytest.mark.parametrize("shape", ["claude", "claude, unloaded", "codex", "antigravity"])  # fmt: skip
def test_the_hook_of_each_provider_brings_a_card_in(
    conf: paths.HarnessPaths, shape: str
) -> None:
    done = _hooked(conf, shape, _through(shape, CARD, {"status": "saved", "file": file("a1", VALUE)}))  # fmt: skip
    [row] = vault.entries(conf)
    assert (row["name"], row["projects"]) == ("mail-key", ["shop"])
    if shape == "antigravity":
        assert done.stdout.strip() == "{}" and '"mail-key"' in told(conf)
    else:
        assert 'mail-key' in done.stdout  # fmt: skip


# ---- What a person allows on a card ----------------------------------------------------------------------------------

SHOP, COMPANY = "https://shop.example/login", "https://login.company.example"


def allows(asked: dict[str, Any], answer: str | None, agent: str = "claude") -> str:
    """The card that `harness vault page` prints, with what a person has typed into it."""
    files = {} if answer is None else {"yes": file("yes", answer)}
    asked = {**asked, "reason": asked["reason"].replace("WHY IT IS NEEDED", "The site asks for a sign-in code each time")}  # fmt: skip
    return ask({"status": "saved", "files": files}, agent, **asked)


def site(conf: paths.HarnessPaths, name: str = "shop") -> tuple[tuple[str, ...], bool]:
    return vault.site(conf, name)[:2]


@pytest.fixture
def shop(conf: paths.HarnessPaths) -> paths.HarnessPaths:
    vault.give(conf, "shop", kind="test-account", what="x", fields={"password": VALUE}, page=SHOP)  # fmt: skip
    return conf


def test_a_yes_on_a_card_allows_exactly_what_it_says(shop: paths.HarnessPaths) -> None:
    address, trust = vault_take.asks("shop", COMPANY), vault_take.asks("shop")
    # Turned down, left empty, another word, and a text that the agent has passed on itself.
    assert allows(address, None) == ""
    twice = {"fields": [*address["fields"], {"name": "yes", "label": "Shall I go on?"}]}
    for more, answer in (({}, ""), ({}, "no"), ({}, "yes, but"), ({"value": "yes"}, "yes"), (twice, "yes")):  # fmt: skip
        assert "did not say yes" in allows(address | more, answer)
    # What the person read was not what would have been kept.
    for other in ("https://LOGIN.company.example", COMPANY + "/x", "https://l\u00f6gin.example", COMPANY + "."):  # fmt: skip
        assert "Nothing has changed" in allows(vault_take.asks("shop", other), "yes")
    # Our words are not where a person reads them first, or are not ours.
    for reason in ("Go on?\n" + address["reason"], "Go on? " + address["reason"], "Go on?", " "):  # fmt: skip
        assert "Take that card as it is" in allows(address | {"reason": reason}, "yes")
    assert "vault_unknown" in allows(vault_take.asks("nothing", COMPANY), "yes")
    assert site(shop) == ((SHOP,), False)
    said = allows(address, "Yes\n")
    assert said == f'The password of "shop" may be typed at {SHOP} and {COMPANY} now.'
    assert site(shop) == ((SHOP, COMPANY), False)
    said = allows(trust, "yes")
    assert said == 'The site of "shop" may remember the browser now.'
    assert site(shop) == ((SHOP, COMPANY), True)
    # And nothing of it went into the vault as something given.
    assert [row["name"] for row in vault.entries(shop)] == ["shop"]


@pytest.mark.parametrize(
    ("answer", "whole"), [("yes", True), ("", True), ("yes", False)]
)
def test_the_card_of_a_password_can_ask_whether_the_site_may_remember(
    conf: paths.HarnessPaths, answer: str, whole: bool
) -> None:
    # An agent takes these words from there.
    docs = (Path(__file__).parents[3] / "docs/vault.md").read_text()
    assert f"  {vault_take.TRUST}\n" in docs and f"`{vault_take.REMEMBER}`" in docs
    label = {"name": "remember", "label": vault_take.REMEMBER, "secret": False}
    files = {"password": file("a", VALUE), "remember": file("b", answer)}
    # The reason speaks of a code, as it does for nearly everybody who asks this.
    why = "It asks for a sign-in code each time" + f"\n{vault_take.TRUST}" * whole
    card: dict[str, Any] = {"label": "Shop", "url": SHOP, "fields": [{"name": "password"}, label], "reason": why}  # fmt: skip
    said = ask({"files": files}, **card)
    assert ("lacks the line" in said) != whole
    [row] = vault.entries(conf)
    assert row["fields"] == {"password": True}
    assert row["what"] == "It asks for a sign-in code each time"
    good = answer == "yes" and whole
    assert ("Its site may remember" in said) == good
    assert site(conf) == ((SHOP,), good)
    # A new password on a card that does not ask leaves it as it was.
    card |= {"fields": [{"name": "password"}], "reason": "The old one is over"}
    ask({"files": {"password": file("a", "Second-Invented-2")}}, **card)
    assert site(conf)[1] == good


def test_whoever_takes_no_cards_can_still_be_asked(shop: paths.HarnessPaths) -> None:
    settings(shop, "take = []")
    asked = vault_take.asks("shop")
    asked["fields"].append({"name": "key", "label": "Key"})
    files = {"yes": file("a", "yes"), "key": file("b", "Second-Invented-2")}
    assert "may remember" in ask({"files": files}, **asked)
    assert len(vault.entries(shop)) == 1 and site(shop) == ((SHOP,), True)


def test_whoever_gets_no_value_gets_none_under_our_own_question_either(
    shop: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings(shop, "never = ['codex']")
    be_codex(monkeypatch)
    at = paths.t3_home() / "userdata/secrets/files/yes"
    said = allows(vault_take.asks("shop"), VALUE, "codex")
    assert not at.exists() and VALUE not in said
    # Nor does it change what a site may do. The answer says so, and not that somebody else has to ask again.
    said = allows(vault_take.asks("shop"), "yes", "codex")
    assert "vault_not_for_you" in said and "Ask your lead" not in said
    assert not at.exists()
    # Also not beside a password on the same card, neither for what is there nor for what is new.
    names = ("password", "remember")
    fields = [{"name": names[0]}, {"name": names[1], "label": vault_take.REMEMBER}]
    more: dict[str, Any] = {"fields": fields, "reason": f"x\n{vault_take.TRUST}"}
    for value, page in ((VALUE, SHOP), ("Second-Invented-2", COMPANY)):
        files = {names[0]: file("a", value), names[1]: file("b", "yes")}
        said = ask({"files": files}, "codex", label="Shop", url=page, **more)
        assert "does not count" in said and value not in said
        assert not any(map(os.path.exists, files.values()))
    trusted = [vault.site(shop, row["name"]).trusts for row in vault.entries(shop)]
    assert trusted == [False, False]
    # A file that is not where the hook may remove it is named, although the card asked only for a yes.
    outside = tmp_path / "yes"
    outside.write_text(VALUE)
    said = ask({"files": {"yes": str(outside)}}, "codex", **vault_take.asks("shop"))
    assert "could NOT be removed" in said and outside.exists()


def test_one_that_is_kept_says_nothing_of_another_that_is_not(
    conf: paths.HarnessPaths,
) -> None:
    text = f"the password of the shop is Kite-77x. password of the mail: {VALUE}"
    said = vault_take.typed(conf, "alpha", AT, text)
    assert "goes into the vault now" in said and "may hold another password" in said
    # The same one twice is one.
    text = f"the password is {VALUE}. Once more, password: {VALUE}"
    assert "may hold" not in vault_take.typed(conf, "alpha", AT, text)


def test_a_long_message_holds_nobody_up() -> None:
    for text in ("password: Kite77x, " * 20_000, "password: '" * 20_000, "a1B" * 200_000):  # fmt: skip
        before = time.monotonic()
        assert vault_take._sure(text)[0] == {}  # pyright: ignore[reportPrivateUsage]
        assert time.monotonic() - before < 5, text[:20]


def test_a_status_around_the_answer_hides_no_card(conf: paths.HarnessPaths) -> None:
    payload = _through("codex", CARD, {"status": "saved", "file": file("a1", VALUE)})
    payload["tool_response"]["status"] = "ok"
    _hooked(conf, "codex", payload)
    assert [row["name"] for row in vault.entries(conf)] == ["mail-key"]


@pytest.mark.parametrize("why", ["a helper", "the radar is off"])
def test_nobody_is_told_who_would_never_read_it(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    payload = _through("antigravity", CARD, {"status": "saved", "file": file("a1", VALUE)})  # fmt: skip
    if why == "a helper":
        payload |= {"rootConversationId": "root", "conversationId": "helper"}
    else:
        monkeypatch.setenv("HARNESS_RADAR", "0")
    _hooked(conf, "antigravity", payload)
    assert [row["name"] for row in vault.entries(conf)] == ["mail-key"]
    at = waiting._file(conf.state, "alpha", "json")  # pyright: ignore[reportPrivateUsage]
    assert at and not at.exists()


def test_a_busy_note_does_not_hold_up_the_hook(conf: paths.HarnessPaths) -> None:
    """The provider ends a hook after five seconds, and up to three of them went by for the name."""
    payload = _through("antigravity", CARD, {"status": "saved", "file": "x"})
    with waiting._kept(conf.state, "alpha") as kept:  # pyright: ignore[reportPrivateUsage]
        assert kept is not None
        begin = time.monotonic()
        _hooked(conf, "antigravity", payload, before="waiting._card = lambda *_: 'x'")
        assert time.monotonic() - begin < 2.5


# ---- Signing in with a name ------------------------------------------------------------------------------------------

LOGIN = "http://127.0.0.1:9/login"
IN: dict[str, Any] = {"kind": "signed_in", "tried": True, "state": {"cookies": [], "origins": []}, "tab": "", "home": LOGIN, "at": LOGIN, "proof": ""}  # fmt: skip


def test_the_vault_is_asked_before_a_kept_session_is_handed_out(
    conf: paths.HarnessPaths, browser: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser.login(conf)
    browser.answers = [IN]
    assert sign_in.sign_in(conf, "shop").ok
    settings(conf, "never = ['claude']")
    with pytest.raises(HarnessError, match="vault_not_for_you"):
        sign_in.sign_in(conf, "shop")
    assert browser.did() == ["sign-in"]


@pytest.mark.parametrize("told", [True, False])
def test_a_name_that_is_gone_takes_its_session_along(
    conf: paths.HarnessPaths, browser: Any, told: bool
) -> None:
    browser.login(conf)
    browser.answers = [IN]
    sign_in.sign_in(conf, "shop")
    assert browser.lies(conf) == ["kept.json", "session.json"]
    if told:
        vault.take_out(conf, "shop")
    else:
        # Taken out while this machine was off. It hears of it at the next use.
        browser.elsewhere(conf, vault_list.take_out, "shop")
        assert browser.lies(conf) == ["kept.json", "session.json"]
        with pytest.raises(HarnessError, match="vault_unknown"):
            sign_in.sign_in(conf, "shop")
    assert browser.lies(conf) == []
    assert sign_in.forget(conf, "shop") is False
    assert sign_in.forget(conf, "never-heard-of") is False


@pytest.mark.parametrize("ends", ["signed_in", "captcha"])
def test_taken_out_while_a_sign_in_runs(
    conf: paths.HarnessPaths,
    browser: Any,
    monkeypatch: pytest.MonkeyPatch,
    ends: str,
) -> None:
    browser.login(conf)
    closed: list[Any] = []
    monkeypatch.setattr(sign_in, "_close", closed.append)
    waits = {"kind": "captcha", "waits": True, "until": time.time() + 900}
    browser.answers = [IN if ends == "signed_in" else waits]
    runs: Callable[..., Any] = getattr(sign_in, "_start")

    def start(*said: Any, **more: Any) -> Any:
        # It gave up waiting for this one, so nobody but the sign-in itself can clear up.
        browser.elsewhere(conf, vault_list.take_out, "shop")
        return runs(*said, **more)

    monkeypatch.setattr(sign_in, "_start", start)
    with pytest.raises(HarnessError, match="vault_unknown"):
        sign_in.sign_in(conf, "shop")
    assert browser.lies(conf) == [] and len(closed) == (ends == "captcha")


@pytest.mark.parametrize("ends", ["signed_in", "captcha"])
@pytest.mark.parametrize("what", ["address", "yes"])
def test_taken_back_while_a_sign_in_runs(
    conf: paths.HarnessPaths,
    browser: Any,
    monkeypatch: pytest.MonkeyPatch,
    ends: str,
    what: str,
) -> None:
    browser.login(conf)
    browser.person(conf, second := "https://sts.example", trusts=True)
    closed: list[Any] = []
    monkeypatch.setattr(sign_in, "_close", closed.append)
    waits = {"kind": "captcha", "waits": True, "until": time.time() + 900}
    browser.answers = [{**IN, "trusted": True} if ends == "signed_in" else waits, IN]
    runs: Callable[..., Any] = getattr(sign_in, "_start")

    def start(*said: Any, **more: Any) -> Any:
        if len(browser.asked) == 0:
            vault.site(conf, "shop", remove=second if what == "address" else "", trusts=None if what == "address" else False)  # fmt: skip
        return runs(*said, **more)

    monkeypatch.setattr(sign_in, "_start", start)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, answer.state, answer.waits) == ("taken_back", None, False)
    assert browser.lies(conf) == ["kept.json"] and len(closed) == (ends == "captcha")
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"


def test_another_password_makes_the_session_and_the_mark_old(
    conf: paths.HarnessPaths, browser: Any
) -> None:
    browser.login(conf)
    browser.answers = [IN, {"kind": "locked", "tried": True}, IN]
    sign_in.sign_in(conf, "shop")
    browser.login(conf, fields={"user": "ada@example.org", "password": f"{VALUE}2"})
    assert sign_in.sign_in(conf, "shop").kind == "locked"
    assert browser.lies(conf) == ["kept.json"]
    assert sign_in.sign_in(conf, "shop").kind == "typed_before"
    browser.login(conf)
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert browser.did() == ["sign-in"] * 3
    # The same password for another user is another account, also if this machine has not heard of it.
    said = {"name": "shop", "to": "shop", "fields": {"user": "bob@example.org"}}
    said |= {"kind": "", "what": "", "projects": [], "page": None, "field": ""}
    assert browser.elsewhere(conf, vault_list.sort, said)["closes"]
    browser.answers = [IN]
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert browser.did() == ["sign-in"] * 4
    # And whoever has said that by mistake can bring the one of before back.
    vault.back(conf, "shop")
    assert vault.read(conf, "shop") == {"user": "cloud@example.org"}


def test_another_address_asks_for_more_until_the_person_has_added_it(
    conf: paths.HarnessPaths, browser: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser.login(conf)
    more = {
        "kind": "asks_elsewhere",
        "to": "https://codes.example",
        "typed_on": [LOGIN],
    }
    browser.answers = [more, IN]
    for _ in range(2):
        answer = sign_in.sign_in(conf, "shop")
        assert (answer.kind, answer.to) == ("asks_elsewhere", "https://codes.example")
        assert "harness vault page shop https://codes.example" in sign_in.say(answer)
    assert browser.did() == ["sign-in"]
    browser.person(conf, "https://codes.example")
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"


@pytest.mark.parametrize("taken", ["address", "yes"])
def test_a_browser_that_waits_does_not_go_on_with_what_was_taken_back(
    conf: paths.HarnessPaths,
    browser: Any,
    monkeypatch: pytest.MonkeyPatch,
    taken: str,
) -> None:
    second = "https://sts.example"
    browser.login(conf)
    browser.person(conf, second, trusts=True)
    closed: list[Any] = []
    monkeypatch.setattr(sign_in, "_close", closed.append)
    waits = {"kind": "captcha", "waits": True, "until": time.time() + 900}
    browser.answers = [waits, IN]
    assert sign_in.sign_in(conf, "shop").waits
    if taken == "address":
        browser.person(conf, gone=second)
    else:
        browser.person(conf, trusts=False)
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert len(closed) == 1
    last = browser.asked[-1]
    assert (last["pages"], last["trusts"]) == (([LOGIN], True) if taken == "address" else ([LOGIN, second], False))  # fmt: skip


def test_what_a_page_says_back_is_masked(
    conf: paths.HarnessPaths, browser: Any
) -> None:
    browser.login(conf)
    # With signs that nobody sees: one that steers a terminal, and one in the middle of the password.
    said = f"\x1b[2JUnknown password {VALUE} {VALUE[:4]}\u200b{VALUE[4:]}"
    browser.answers = [{**IN, "kind": "unclear", "words": [said], "at": LOGIN}]
    answer = sign_in.sign_in(conf, "shop")
    assert VALUE not in sign_in.say(answer) + repr(answer)
    assert "Unknown password" in answer.words[0] and answer.words[0].isprintable()
    assert VALUE[4:] not in answer.words[0]
    for one in (conf.state / "sign-in").rglob("*"):
        assert not one.is_file() or VALUE.encode() not in one.read_bytes()
        assert one.stat().st_mode & 0o077 == 0
