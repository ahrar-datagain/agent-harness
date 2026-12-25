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
from harness_core import actor, paths, vault, vault_take, waiting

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
    # Many tests at once make a machine slow, and only one of these is about that.
    monkeypatch.setattr(vault_take, "WAIT_S", 30.0)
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
    with monkeypatch.context() as patch:
        be_codex(patch)
        settings(conf, "users = ['claude']")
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
        ("keeper = 'nobody-knows-it'", VALUE, {}),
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
    assert (row["kind"], row["chat"], row["thread"]) == ("unsorted", 1, "alpha")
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
    ],
)
def test_only_the_value_itself_is_kept_and_not_what_stands_around_it(
    text: str, values: list[str]
) -> None:
    sure, _ = vault_take._sure(text)  # pyright: ignore[reportPrivateUsage]
    assert [*sure] == values


def test_what_goes_wrong_is_said(
    conf: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf.ensure_state_dir(conf.state / "vault")
    (conf.state / "vault/vault.sqlite3").write_text("this is no list " * 99)
    said = one()
    assert "was not put into the vault (DatabaseError)" in said and VALUE not in said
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


@pytest.mark.parametrize("shape", ["claude", "codex", "antigravity"])
def test_the_hook_of_each_provider_brings_a_card_in(
    conf: paths.HarnessPaths, shape: str
) -> None:
    asked = {"label": "Mail key", "reason": "To send mail", "delivery": "file"}
    payload = _through(shape, asked, {"status": "saved", "file": file("a1", VALUE)})
    here = os.getcwd()
    # Antigravity says where the thread works, and runs the hook somewhere else.
    payload |= {"workspacePaths": [here]} if shape == "antigravity" else {"cwd": here}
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
        cwd="/" if shape == "antigravity" else here,
    )
    assert (done.returncode, VALUE in done.stdout + done.stderr) == (0, False)
    [row] = vault.entries(conf)
    assert (row["name"], row["projects"]) == ("mail-key", ["shop"])
    if shape == "antigravity":
        assert done.stdout.strip() == "{}" and '"mail-key"' in told(conf)
    else:
        assert 'mail-key' in done.stdout  # fmt: skip
