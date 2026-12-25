"""What a sign-in leaves behind for the vault and for whoever comes next. The browser itself is in `test_sign_in_browser.py`."""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from harness_cli import main
from harness_core import files, paths, sign_in, ui_proof, vault, vault_ask, vault_list
from harness_core.errors import HarnessError

PASSWORD = "Invented+Pass/77 é"
OTHER = "Another-Invented-1"
PAGE = "http://127.0.0.1:9/login"
ME = vault.Who("claude", "thread-1", "one", "shop")
IS = {"me": ME}
RUNNER = Path(sign_in.__file__).with_name("_sign_in.cjs")
STATE: dict[str, list[Any]] = {"cookies": [], "origins": []}
IN: dict[str, Any] = {"kind": "signed_in", "tried": True, "state": STATE, "tab": "", "home": PAGE, "at": PAGE, "proof": ""}  # fmt: skip


def nobody(*_: object) -> None:
    pass


def me(*_: object) -> vault.Who:
    return IS["me"]


class Browser:
    """Stands in for the browser: gives the answers it was told to, and remembers what it was asked."""

    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []

    def __call__(self, chosen: sign_in.Settings, what: dict[str, Any], *, window: bool) -> dict[str, Any]:  # fmt: skip
        self.asked.append({**what, "window": window})
        return {"folder": "/nowhere", **self.answers.pop(0)}

    def did(self) -> list[str]:
        return [one["do"] for one in self.asked]


@pytest.fixture
def conf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, the_vault: Any) -> paths.HarnessPaths:  # fmt: skip
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(vault, "who", me)
    conf = paths.resolve()
    the_vault.let_in(conf)
    return conf


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch) -> Browser:
    one = Browser()
    monkeypatch.setattr(sign_in, "_start", one)
    return one


def give(conf: paths.HarnessPaths, **more: Any) -> None:
    said: dict[str, Any] = {
        "kind": "test-account",
        "what": "the shop",
        "fields": {"user": "cloud@example.org", "password": PASSWORD},
        "shown": ["user"],
        "page": PAGE,
    }
    vault.give(conf, "shop", **said | more)


def allow(conf: paths.HarnessPaths, *more: str, gone: str = "", trusts: bool | None = None, name: str = "shop") -> None:  # fmt: skip
    """What a person says about the name: its further addresses, and whether a site may remember the browser."""
    for one in more:
        vault.site(conf, name, add=one, person=True)
    if gone or trusts is not None:
        vault.site(conf, name, remove=gone, trusts=trusts, person=True)


def worked(conf: paths.HarnessPaths) -> int | None:
    """Whether the vault has heard a no or a yes of the value that is there now."""
    [row] = [row for row in vault.entries(conf) if row["name"] == "shop"]
    return 0 if row["broken"] else 1 if row["worked_at"] else None


def elsewhere(conf: paths.HarnessPaths, do: Callable[..., Any], *said: Any) -> Any:
    """Another machine does it, so nothing of this one hears of it."""
    with vault_ask.Server(conf, ME) as v:
        return do(v, ME, *said)


def kept(conf: paths.HarnessPaths) -> list[str]:
    return sorted(one.name for one in (conf.state / "sign-in").glob("*/*.*") if "lock" not in one.name)  # fmt: skip


def test_the_vault_is_asked_before_a_kept_session_is_handed_out(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    browser.answers = [IN]
    assert sign_in.sign_in(conf, "shop").ok
    monkeypatch.setitem(IS, "me", ME._replace(agent="codex"))
    conf.vault_toml.write_text("never = ['codex']\n")
    conf.vault_toml.chmod(0o600)
    with pytest.raises(HarnessError, match="vault_not_for_you"):
        sign_in.sign_in(conf, "shop")
    assert browser.did() == ["sign-in"]


@pytest.mark.parametrize("told", [True, False])
def test_a_name_that_is_gone_takes_its_session_along(
    conf: paths.HarnessPaths, browser: Browser, told: bool
) -> None:
    give(conf)
    browser.answers = [IN]
    sign_in.sign_in(conf, "shop")
    assert kept(conf) == ["kept.json", "session.json"]
    if told:
        vault.take_out(conf, "shop")
    else:
        # Taken out while this machine was off. It hears of it at the next use.
        elsewhere(conf, vault_list.take_out, "shop")
        assert kept(conf) == ["kept.json", "session.json"]
        with pytest.raises(HarnessError, match="vault_unknown"):
            sign_in.sign_in(conf, "shop")
    assert kept(conf) == []
    assert sign_in.forget(conf, "shop") is False
    assert sign_in.forget(conf, "never-heard-of") is False


def test_a_take_out_does_not_wait_until_a_running_sign_in_is_over(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    browser.answers = [IN]
    sign_in.sign_in(conf, "shop")
    monkeypatch.setattr(vault, "BUSY_S", 0.2)
    [lock] = (conf.state / "sign-in").glob("*/lock")
    begun = time.monotonic()
    with files.exclusive_lock(lock, timeout_s=1):
        vault.take_out(conf, "shop")
    assert time.monotonic() - begun < 5
    with pytest.raises(HarnessError, match="vault_unknown"):
        sign_in.sign_in(conf, "shop")
    assert kept(conf) == []


@pytest.mark.parametrize("ends", ["signed_in", "captcha"])
def test_taken_out_while_a_sign_in_runs(
    conf: paths.HarnessPaths,
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
    ends: str,
) -> None:
    give(conf)
    closed: list[Any] = []
    monkeypatch.setattr(sign_in, "_close", closed.append)
    waits = {"kind": "captcha", "waits": True, "until": time.time() + 900}
    browser.answers = [IN if ends == "signed_in" else waits]
    runs: Callable[..., Any] = getattr(sign_in, "_start")

    def start(*said: Any, **more: Any) -> Any:
        # It gave up waiting for this one, so nobody but the sign-in itself can clear up.
        elsewhere(conf, vault_list.take_out, "shop")
        return runs(*said, **more)

    monkeypatch.setattr(sign_in, "_start", start)
    with pytest.raises(HarnessError, match="vault_unknown"):
        sign_in.sign_in(conf, "shop")
    assert kept(conf) == [] and len(closed) == (ends == "captcha")


@pytest.mark.parametrize("ends", ["signed_in", "captcha"])
@pytest.mark.parametrize("what", ["address", "yes"])
def test_taken_back_while_a_sign_in_runs(
    conf: paths.HarnessPaths,
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
    ends: str,
    what: str,
) -> None:
    give(conf)
    allow(conf, second := "https://sts.example", trusts=True)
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
    assert kept(conf) == ["kept.json"] and len(closed) == (ends == "captcha")
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"


def test_what_was_taken_back_goes_without_another_sign_in(
    conf: paths.HarnessPaths, browser: Browser
) -> None:
    give(conf)
    assert sign_in.look_again(conf, "shop") is False
    allow(conf, "https://sts.example", "https://more.example")
    browser.answers = [IN]
    sign_in.sign_in(conf, "shop")
    assert sign_in.look_again(conf, "shop") is False
    assert "session.json" in kept(conf)
    # Whoever takes it back at the vault has to do no more.
    allow(conf, gone="https://sts.example")
    assert kept(conf) == ["kept.json"]
    assert sign_in.look_again(conf, "shop") is False


@pytest.mark.parametrize("code", ["vault_silent", "vault_other_project"])
def test_a_session_goes_if_nobody_says_what_holds_now(
    conf: paths.HarnessPaths,
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
) -> None:
    """Whoever hears that something was taken back can't always ask what."""
    give(conf)
    browser.answers = [IN]
    sign_in.sign_in(conf, "shop")

    def silent(*_: object, **__: object) -> vault.Site:
        raise HarnessError(code)

    monkeypatch.setattr(vault, "site", silent)
    assert sign_in.look_again(conf, "shop") is True
    assert kept(conf) == ["kept.json"]


@pytest.mark.parametrize("says", ["silent", "gone", "holds"])
@pytest.mark.parametrize(
    "lies", ["the lock", "marks", "a session", "a browser that waits", "another version"]
)  # fmt: skip
def test_whatever_lies_there_the_next_sign_in_works(
    conf: paths.HarnessPaths,
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
    lies: str,
    says: str,
) -> None:
    """After somebody has looked again, in every state that a folder can be in."""
    give(conf)
    sts = "https://sts.example"
    allow(conf, sts)
    monkeypatch.setattr(sign_in, "_close", nobody)
    monkeypatch.setattr(sign_in, "_ask", nobody)
    waits = {"kind": "captcha", "waits": True, "until": time.time() + 900}
    browser.answers = [waits if lies == "a browser that waits" else IN]
    sign_in.sign_in(conf, "shop")
    [folder] = (conf.state / "sign-in").iterdir()
    if lies == "the lock":
        # As after a take-out, or after a sign-in that the vault has refused.
        sign_in.forget(conf, "shop")
        assert kept(conf) == []
    elif lies == "marks":
        (folder / "session.json").unlink()
    elif lies == "another version":
        files.atomic_write(folder / "kept.json", b'{"form": 0}')
    if says == "gone":
        with monkeypatch.context() as quiet:
            quiet.setattr(vault, "_session", nobody)
            allow(conf, gone=sts)
    with monkeypatch.context() as quiet:
        if says == "silent":

            def silent(*_: object, **__: object) -> vault.Site:
                raise HarnessError("vault_silent")

            quiet.setattr(vault, "site", silent)
        sign_in.look_again(conf, "shop")
    session = (folder / "session.json").exists()
    assert session == (lies == "a session" and says == "holds")
    browser.answers = [IN]
    if session:
        browser.answers = [{"kind": "kept", "state": {}, "words": []}]
    assert sign_in.sign_in(conf, "shop").ok


def test_a_window_gives_one_more_try_and_not_any_number(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    monkeypatch.setenv("DISPLAY", ":1")
    robot = {"kind": "captcha", "tried": True}
    browser.answers = [robot, robot, IN]
    kinds = [sign_in.sign_in(conf, "shop", window=one).kind for one in (False, False, True, True)]  # fmt: skip
    assert kinds == ["captcha", "typed_before", "captcha", "typed_before"]


def test_the_command_says_how_it_ended(
    conf: paths.HarnessPaths,
    browser: Browser,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    give(conf)
    code = tmp_path / "code"
    code.write_text("112233\n")
    enter = ["vault", "sign-in", "shop"]
    more = ["--start", "http://127.0.0.1:9/", "--proof", "Hello"]
    browser.answers = [IN, {**IN, "kind": "unclear", "proof": ""}]
    assert main([*enter, *more]) == 0
    said = capfd.readouterr().out
    assert "session.json" in said and PASSWORD not in said
    asked = browser.asked[0]
    assert (asked["start"], asked["proof"], asked["window"]) == (more[1], "Hello", False)  # fmt: skip
    sign_in.forget(conf, "shop")
    assert main(["vault", "--json", *enter[1:]]) == 3
    said = json.loads(capfd.readouterr().out)
    assert (said["ok"], said["kind"]) == (False, "unclear")
    assert main([*enter, "--code-file", str(code)]) == 3
    assert "112233" not in str(capfd.readouterr())
    assert main([*enter, "--refused"]) == 0
    assert "Tell the person once" in capfd.readouterr().out
    assert worked(conf) == 0
    assert main(enter) == 3
    assert "has to be given anew" in " ".join(capfd.readouterr().err.split())
    assert main([*enter, "--start", "ftp://shop.example"]) == 3
    assert "--start takes" in capfd.readouterr().err
    vault.give(conf, "bare", kind="service-key", what="a key", fields={"key": OTHER})
    assert main(["vault", "sign-in", "bare"]) == 3
    assert "has no address for this name" in " ".join(capfd.readouterr().err.split())


def test_a_vault_that_does_not_answer_costs_no_session(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    browser.answers = [IN, {**IN, "kind": "kept"}]
    sign_in.sign_in(conf, "shop")

    def silent(*_: Any, **__: Any) -> Any:
        raise HarnessError("vault_silent")

    with monkeypatch.context() as patch:
        patch.setattr(vault, "using", silent)
        with pytest.raises(HarnessError, match="vault_silent"):
            sign_in.sign_in(conf, "shop")
    assert sign_in.sign_in(conf, "shop").kind == "kept"


@pytest.mark.parametrize("kind", ["signed_in", "refused"])
def test_the_vault_goes_silent_right_after_the_sign_in(
    conf: paths.HarnessPaths,
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    give(conf)
    browser.answers = [{**IN, "kind": kind}, {**IN, "kind": "kept"}]

    def silent(self: vault.Entry, ok: bool) -> None:
        raise HarnessError("vault_silent")

    with monkeypatch.context() as patch:
        patch.setattr(vault.Entry, "worked", silent)
        if kind == "signed_in":
            assert sign_in.sign_in(conf, "shop").ok
            assert sign_in.sign_in(conf, "shop").kind == "kept"
            return
        with pytest.raises(HarnessError, match="vault_silent"):
            sign_in.sign_in(conf, "shop")
    # The vault doesn't know that it was refused, so this machine holds it back.
    assert sign_in.sign_in(conf, "shop").kind == "refused"
    assert browser.did() == ["sign-in"]


def test_who_waited_does_not_type_what_was_refused_in_the_meantime(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    browser.answers = [{"kind": "refused", "tried": True}, IN, IN]
    runs: Callable[..., Any] = getattr(sign_in, "_start")
    came: list[str] = []

    def second() -> None:
        try:
            came.append(sign_in.sign_in(conf, "shop").kind)
        except HarnessError as exc:
            came.append(exc.code)

    others = [threading.Thread(target=second) for _ in range(2)]

    def start(*said: Any, **more: Any) -> Any:
        for one in others:
            if one.ident is None:
                one.start()
        time.sleep(0.5)
        return runs(*said, **more)

    monkeypatch.setattr(sign_in, "_start", start)
    assert sign_in.sign_in(conf, "shop").kind == "refused"
    for one in others:
        one.join(20)
    assert came == ["vault_broken"] * 2 and browser.did() == ["sign-in"]


def test_another_password_makes_the_session_and_the_mark_old(
    conf: paths.HarnessPaths, browser: Browser
) -> None:
    give(conf)
    browser.answers = [IN, {"kind": "locked", "tried": True}, IN]
    sign_in.sign_in(conf, "shop")
    give(conf, fields={"user": "ada@example.org", "password": OTHER})
    assert sign_in.sign_in(conf, "shop").kind == "locked"
    assert kept(conf) == ["kept.json"]
    assert sign_in.sign_in(conf, "shop").kind == "typed_before"
    give(conf)
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert browser.did() == ["sign-in"] * 3
    # The same password for another user is another account, also if this machine has not heard of it.
    said = {"name": "shop", "to": "shop", "fields": {"user": "bob@example.org"}}
    said |= {"kind": "", "what": "", "projects": [], "page": None, "field": ""}
    assert elsewhere(conf, vault_list.sort, said)["closes"]
    browser.answers = [IN]
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert browser.did() == ["sign-in"] * 4
    # And whoever has said that by mistake can bring the one of before back.
    vault.back(conf, "shop")
    assert vault.read(conf, "shop") == {"user": "cloud@example.org"}


@pytest.mark.parametrize(
    ("kind", "tried", "vault_hears", "again"),
    [
        ("signed_in", True, 1, "kept"),
        ("stays_there", True, 1, "sign-in"),
        ("refused", True, 0, "vault_broken"),
        ("locked", True, None, "typed_before"),
        ("locked", False, None, "typed_before"),
        ("down", True, None, "typed_before"),
        ("slow", True, None, "typed_before"),
        ("broke", True, None, "typed_before"),
        ("sent_on", True, None, "typed_before"),
        ("new_password", False, None, "sign-in"),
        ("over", False, None, "sign-in"),
        ("in_address", False, None, "sign-in"),
        ("other_address", False, None, "sign-in"),
        ("unreachable", False, None, "sign-in"),
        ("captcha", False, None, "sign-in"),
    ],
)
def test_who_hears_of_it_and_whether_it_is_typed_again(
    conf: paths.HarnessPaths,
    browser: Browser,
    kind: str,
    tried: bool,
    vault_hears: int | None,
    again: str,
) -> None:
    give(conf)
    browser.answers = [{**IN, "kind": kind, "tried": tried}, {**IN, "kind": "kept" if again == "kept" else "signed_in"}]  # fmt: skip
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, worked(conf)) == (kind, vault_hears)
    assert sign_in.say(answer)
    if again == "vault_broken":
        with pytest.raises(HarnessError, match=again):
            sign_in.sign_in(conf, "shop")
    elif again == "sign-in":
        sign_in.sign_in(conf, "shop")
        assert browser.did() == ["sign-in"] * 2
    else:
        assert sign_in.sign_in(conf, "shop").kind == again


def test_a_mark_ends_by_itself(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    browser.answers = [{"kind": "down", "tried": True}, IN]
    sign_in.sign_in(conf, "shop")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + sign_in.SOON_S - 5)
    assert sign_in.sign_in(conf, "shop").kind == "typed_before"
    monkeypatch.setattr(time, "time", lambda: now + sign_in.SOON_S + 5)
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"


def test_nobody_can_tell_what_came_after_the_code(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The site has taken the password by then, and still somebody has to look before it goes on."""
    give(conf)
    unclear = {**IN, "kind": "unclear", "tried": False, "words": ["Hm"]}
    browser.answers = [unclear, unclear, unclear, IN]
    sign_in.sign_in(conf, "shop")
    assert sign_in.sign_in(conf, "shop").words == ("Hm",)
    sign_in.settle(conf, "shop", "not_judged")
    assert sign_in.sign_in(conf, "shop").kind == "unclear"
    assert browser.did() == ["sign-in"] * 2
    # Nobody has looked for a day.
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + sign_in.DAY_S + 5)
    assert sign_in.sign_in(conf, "shop").kind == "unclear"
    assert browser.did() == ["sign-in"] * 3


def test_a_site_that_knows_the_browser_is_not_made_to_ask_again(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    known, gone = ({"name": name, "value": "x", "expires": time.time() + more} for name, more in (("known", 900), ("gone", -900)))  # fmt: skip
    tab = {"name": "sid", "value": "x", "expires": -1}
    after: dict[str, Any] = {**IN, "state": {"cookies": [known, gone, tab], "origins": []}}  # fmt: skip
    dead: dict[str, Any] = {"kind": "dead", "words": []}
    code = {"kind": "code", "waits": True, "until": time.time() + 900, "tried": False}
    monkeypatch.setattr(sign_in, "OFTEN", (9, 600))
    browser.answers = [
        after,
        dead,
        code,
        dead,
        after,
        dead,
        {"kind": "no_form"},
        after,
        after,
    ]
    allow(conf, trusts=True)
    sign_in.sign_in(conf, "shop")
    # The site was not told to remember anything, so nothing of the old session goes into the new one.
    assert sign_in.sign_in(conf, "shop").waits
    assert (browser.asked[-1]["device"], browser.asked[-1]["trusts"]) == ([], True)

    def coded(waits: Any, message: Any, seconds: float) -> dict[str, Any]:
        return {**after, "words": [f"We got {message.get('code')}"], "trusted": True}

    monkeypatch.setattr(sign_in, "_ask", coded)
    done = sign_in.sign_in(conf, "shop", code="123456\n")
    assert (done.kind, done.trusted, "123456" in str(done)) == (
        "signed_in",
        True,
        False,
    )
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert browser.asked[-1]["device"] == [known]
    # Now the site sends it past the sign-in, because of what it still knows. The next one begins with nothing.
    assert sign_in.sign_in(conf, "shop").kind == "no_form"
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert browser.asked[-1]["device"] == []
    # The person takes the yes back. The session knows of it too, so that goes as well.
    allow(conf, trusts=False)
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert [browser.asked[-1][one] for one in ("do", "trusts", "device")] == [
        "sign-in",
        False,
        [],
    ]


def test_an_address_that_is_taken_away(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = "https://sts.example"
    give(conf)
    allow(conf, second)
    on = {**IN, "typed_on": [second]}
    browser.answers = [on, {**IN, "kind": "kept"}, {"kind": "locked", "tried": True}]
    first = sign_in.sign_in(conf, "shop")
    assert first.typed_on == (second,) and second in sign_in.say(first)
    assert browser.asked[-1]["pages"] == [PAGE, second]
    # One more is no reason to sign in again.
    allow(conf, "https://more.example")
    assert sign_in.sign_in(conf, "shop").kind == "kept"
    allow(conf, gone=second)
    assert sign_in.sign_in(conf, "shop").kind == "locked"
    assert kept(conf) == ["kept.json"]
    # What is known about the password stays, whatever happens to the addresses.
    allow(conf, second)
    assert sign_in.sign_in(conf, "shop").kind == "typed_before"
    assert browser.did() == ["sign-in", "check", "sign-in"]


def test_another_address_asks_for_more_until_the_person_has_added_it(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf)
    more = {"kind": "asks_elsewhere", "to": "https://codes.example", "typed_on": [PAGE]}
    browser.answers = [more, IN]
    for _ in range(2):
        answer = sign_in.sign_in(conf, "shop")
        assert (answer.kind, answer.to) == ("asks_elsewhere", "https://codes.example")
        assert "harness vault page shop https://codes.example" in sign_in.say(answer)
    assert browser.did() == ["sign-in"]
    allow(conf, "https://codes.example")
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"


@pytest.mark.parametrize("taken", ["address", "yes"])
def test_a_browser_that_waits_does_not_go_on_with_what_was_taken_back(
    conf: paths.HarnessPaths,
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
    taken: str,
) -> None:
    second = "https://sts.example"
    give(conf)
    allow(conf, second, trusts=True)
    closed: list[Any] = []
    monkeypatch.setattr(sign_in, "_close", closed.append)
    waits = {"kind": "captcha", "waits": True, "until": time.time() + 900}
    browser.answers = [waits, IN]
    assert sign_in.sign_in(conf, "shop").waits
    if taken == "address":
        allow(conf, gone=second)
    else:
        allow(conf, trusts=False)
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert len(closed) == 1
    last = browser.asked[-1]
    assert (last["pages"], last["trusts"]) == (([PAGE], True) if taken == "address" else ([PAGE, second], False))  # fmt: skip


def test_a_page_can_not_choose_what_the_person_runs() -> None:
    for kind in ("other_address", "asks_elsewhere"):
        text = sign_in.say(sign_in.Answer("shop", kind, to="https://sts.example"))
        assert "\n  harness vault page shop https://sts.example\n" in f"{text}\n"
        for to in ("null", "http://shop.example", "https://x$(id);y.example"):
            nowhere = sign_in.say(sign_in.Answer("shop", kind, to=to))
            assert "harness vault" not in nowhere and "can't be added" in nowhere


def test_the_folder_has_a_short_name(monkeypatch: pytest.MonkeyPatch) -> None:
    where: Callable[[], Path] = getattr(sign_in, "_temporary")
    mac = "/var/folders/zz/zyxvpxvq6csfxvn_n0000000000000/T"
    for usual, there in (("/tmp", "/tmp"), ("/scratch/me", "/scratch/me"), (mac, "/tmp")):  # fmt: skip
        monkeypatch.setattr("tempfile.tempdir", usual)
        assert str(where()) == there


def test_what_a_machine_left_that_went_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:  # fmt: skip
    import socket

    # Short, because the name of a socket has room for a hundred signs only.
    temp = Path(tempfile.mkdtemp(prefix="hs-"))
    try:
        monkeypatch.setattr(sign_in, "_temporary", lambda: temp)
        old, new, waits = (temp / f"harness-sign-in-{one}" for one in ("old", "new", "waits"))  # fmt: skip
        for one in (old, new, waits, temp / "other"):
            (one / "profile").mkdir(parents=True)
            (one / "profile" / "Cookies").write_text("x")
        with socket.socket(socket.AF_UNIX) as line:
            line.bind(str(waits / "s"))
            line.listen()
            long_ago = time.time() - 3 * sign_in.WAIT_S
            for one in (old, waits, temp / "other"):
                os.utime(one, (long_ago, long_ago))
            getattr(sign_in, "_sweep")()
        assert sorted(one.name for one in temp.iterdir()) == ["harness-sign-in-new", "harness-sign-in-waits", "other"]  # fmt: skip
    finally:
        shutil.rmtree(temp)


@pytest.mark.parametrize("kind", ["down", "unreachable", "slow", "no_browser"])
def test_trouble_at_the_site_does_not_cost_the_session(
    conf: paths.HarnessPaths, browser: Browser, kind: str
) -> None:
    give(conf)
    browser.answers = [IN, {"kind": kind}, {**IN, "kind": "kept"}]
    sign_in.sign_in(conf, "shop")
    assert sign_in.sign_in(conf, "shop").kind == kind
    assert sign_in.sign_in(conf, "shop").kind == "kept"
    assert browser.did() == ["sign-in", "check", "check"]


def test_a_kept_session_is_looked_at_without_the_password(
    conf: paths.HarnessPaths, browser: Browser
) -> None:
    give(conf)
    browser.answers = [IN, {"kind": "dead", "words": []}, IN]
    sign_in.sign_in(conf, "shop")
    assert sign_in.sign_in(conf, "shop").kind == "signed_in"
    assert browser.did() == ["sign-in", "check", "sign-in"]
    assert PASSWORD not in json.dumps(browser.asked[1], ensure_ascii=False)


def test_a_new_text_that_is_wrong_does_not_cost_the_session(
    conf: paths.HarnessPaths, browser: Browser
) -> None:
    give(conf)
    dead: dict[str, Any] = {"kind": "dead", "words": []}
    browser.answers = [IN, dead, {**IN, "kind": "kept"}]
    sign_in.sign_in(conf, "shop")
    assert sign_in.sign_in(conf, "shop", proof="Dashbord").kind == "kept"
    assert browser.did() == ["sign-in", "check", "check"]


def test_what_a_page_says_back_is_masked(
    conf: paths.HarnessPaths, browser: Browser
) -> None:
    give(conf)
    # With signs that nobody sees: one that steers a terminal, and one in the middle of the password.
    said = f"\x1b[2JUnknown password {PASSWORD} {PASSWORD[:4]}\u200b{PASSWORD[4:]}"
    browser.answers = [{**IN, "kind": "unclear", "words": [said], "at": PAGE}]
    answer = sign_in.sign_in(conf, "shop")
    assert PASSWORD not in sign_in.say(answer) + repr(answer)
    assert "Unknown password" in answer.words[0] and answer.words[0].isprintable()
    assert PASSWORD[4:] not in answer.words[0]
    for one in (conf.state / "sign-in").rglob("*"):
        assert not one.is_file() or PASSWORD.encode() not in one.read_bytes()
        assert one.stat().st_mode & 0o077 == 0


def test_what_cannot_be_typed_is_said_before_a_browser_starts(
    conf: paths.HarnessPaths, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    give(conf, page="")
    with pytest.raises(HarnessError, match="sign_in_no_page"):
        sign_in.sign_in(conf, "shop")
    vault.take_out(conf, "shop")
    give(conf, fields={"user": "ada", "one": "invented 1", "two": "invented 2"})
    with pytest.raises(HarnessError, match="sign_in_no_password"):
        sign_in.sign_in(conf, "shop")
    vault.take_out(conf, "shop")
    give(conf)
    with pytest.raises(HarnessError, match="invalid_http_url"):
        sign_in.sign_in(conf, "shop", start="file:///etc/passwd")
    for key in ("DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "1 2 3 4")
    with pytest.raises(HarnessError, match="sign_in_no_screen"):
        sign_in.sign_in(conf, "shop", window=True)
    with pytest.raises(HarnessError, match="sign_in_nothing_open"):
        sign_in.settle(conf, "shop", "refused")
    assert not browser.asked


def test_the_settings(conf: paths.HarnessPaths, browser: Browser) -> None:
    assert sign_in.settings(conf) == ("", "")
    conf.ensure_config_dir(conf.sign_in_toml.parent)
    conf.sign_in_toml.write_text('screen = ":99"\nseen_at = "http://127.0.0.1:1"\n')
    assert sign_in.settings(conf) == (":99", "http://127.0.0.1:1")
    give(conf)
    # Every sign-in is on that screen, so nobody has to ask for a window.
    waits = {"kind": "captcha", "waits": True, "until": time.time() + 60}
    browser.answers = [waits]
    said = sign_in.say(sign_in.sign_in(conf, "shop"))
    assert "http://127.0.0.1:1" in said and "until" in said
    for wrong in ("screan = ':99'", "screen = 99", "screen"):
        conf.sign_in_toml.write_text(wrong)
        with pytest.raises(HarnessError, match="sign_in_settings"):
            sign_in.settings(conf)


def test_every_answer_has_words() -> None:
    kinds = set(getattr(sign_in, "_SAYS"))
    text = RUNNER.read_text()
    import re

    said = set(re.findall(r"new Stop\('(\w+)'|stop\('(\w+)'\)|kind: '(\w+)'|return '(\w+)';", text))  # fmt: skip
    ours = {one for group in said for one in group if one}
    # `in` and what stands in the page's own functions are no answers, `closed` and `dead` stay inside.
    assert ours - {"in", "closed", "dead", "none", "pressed"} <= kinds
    for kind in kinds:
        assert "{" not in sign_in.say(sign_in.Answer("shop", kind, at="x", to="y"))
    for code in re.findall(r'HarnessError\(\s*"(sign_in_\w+)"', Path(sign_in.__file__).read_text()):  # fmt: skip
        assert code in sign_in.ERRORS


# ---- The parts of the browser half that need no browser -------------------------------------------------------------


@pytest.fixture(scope="module")
def node() -> str:
    found = shutil.which("node")
    if not found:
        pytest.skip("Node.js is not here")
    return found


@pytest.fixture
def js(node: str) -> Callable[[str], Any]:
    def run(code: str) -> Any:
        whole = f"const m = require({json.dumps(str(RUNNER))}); m.set({{password: {json.dumps(PASSWORD)}, user: 'u', pages: ['https://a.example/in', 'https://c.example/'], origins: ['https://a.example', 'https://c.example']}});"
        whole += f"process.stdout.write(JSON.stringify((() => {{ {code} }})()))"
        done = subprocess.run([node, "-e", whole], capture_output=True, text=True, timeout=20)  # fmt: skip
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    return run


def test_which_requests_may_leave(js: Callable[[str], Any]) -> None:
    word = "encodeURIComponent(p)"
    got = js(f"""
      const p = {json.dumps(PASSWORD)}; m.way.typed = true;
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


def test_a_short_password_is_an_ordinary_word_elsewhere(js: Callable[[str], Any]) -> None:  # fmt: skip
    assert js("m.set({password: 'demo', user: 'u'}); return ['/demo/login', 'a=demo&b=1', 'env: demo', '{\"p\":\"demo\"}'].map(m.carries);") == [False, True, False, True]  # fmt: skip
    # A page's own script can put it into its address without asking anybody, and the address is written down.
    page = "https://a.example"
    assert js(f"""const w = encodeURIComponent({json.dumps(PASSWORD)}); m.set({{page: '{page}/in', user: 'u', password: {json.dumps(PASSWORD)}}});
      return ['/home?tab=2#/orders', '/home#pw=' + w, '/home?a=1&pw=' + w, '/home/' + w + '/x'].map((one) => m.writable('{page}' + one));""") == [
        f"{page}/home?tab=2#/orders", f"{page}/home", f"{page}/home", f"{page}/in"]  # fmt: skip


def test_a_line_that_stays_open_counts_as_sent(js: Callable[[str], Any]) -> None:
    got = js(f"""
      const said = JSON.stringify({{password: {json.dumps(PASSWORD)}}});
      m.overLine('wss://b.example/x', said); const before = [m.way.after, m.way.left]; m.way.typed = true;
      m.overLine('wss://a.example/x', 'ping'); const ping = [m.way.after, m.way.left];
      m.overLine('wss://a.example/x', Buffer.from(said)); const own = [...m.way.sentTo];
      m.overLine('wss://b.example/x', said); return [before, ping, own, m.way.left, [...m.way.sentTo]];""")
    assert got == [[0, False], [1, False], [], True, ["https://b.example"]]


def test_a_way_to_sign_out_is_not_enough(js: Callable[[str], Any]) -> None:
    said = {
        "Approve the sign-in request on your phone. Enter 42 there.": False,
        "We sent a notification to your mobile device.": False,
        "Bestätigen Sie die Anmeldung in der App": False,
        "Your overview": True,
        "Approve request\nDecline request\n14 open requests": True,
        "Confirm order\nOpen device list": True,
        "Confirm your phone number to keep your account safe": True,
    }
    got = js(f"""const seen = (lines) => ({{password: 0, code: false, captcha: false, foreign: '', question: false, out: true, proof: false, lines}});
      const none = {{out: false, lines: []}};
      return [...{json.dumps(list(said))}.map((t) => m.isIn(seen(t.split('\\n')), none)), m.isIn({{...seen([]), question: true}}, none)];""")
    assert got == [*said.values(), False]


def test_a_yes_on_the_phone(js: Callable[[str], Any]) -> None:
    said = {
        "Open your Authenticator app, and enter the number shown to sign in.": True,
        "Approve sign in request": True,
        "We sent a notification to your mobile device.": True,
        "Bestätigen Sie die Anmeldung in der App": True,
        "Aprueba la solicitud en tu teléfono": True,
        "Your overview": False,
        "Invalid user name or password": False,
    }
    got = js(f"return {json.dumps(list(said))}.map((t) => m.APPROVE.test(t));")
    assert dict(zip(said, got, strict=True)) == said


def test_what_a_page_says_about_it(js: Callable[[str], Any]) -> None:
    said = {
        "Invalid user name or password. 4 tries left before your account is locked.": "refused",
        "Incorrect password": "refused",
        "Das Passwort ist falsch.": "refused",
        "Usuario o contraseña incorrectos": "refused",
        "Your account has been locked. Contact support.": "locked",
        "Too many attempts": "locked",
        "Ihr Konto ist gesperrt": "locked",
        "Welcome back": "",
        "Enter the characters you see": "",
    }
    got = js(f"return {json.dumps(list(said))}.map((t) => m.LOCKED.test(t.replace(m.NOT_YET, '')) ? 'locked' : m.REFUSED.test(t) ? 'refused' : '');")  # fmt: skip
    assert dict(zip(said, got, strict=True)) == said


def test_a_browser_that_cannot_start_leaves_nothing(
    conf: paths.HarnessPaths, node: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real start, pipe and end, with a Playwright that is none."""
    temp = tmp_path / "t"
    temp.mkdir()
    monkeypatch.setattr(sign_in, "_temporary", lambda: temp)
    found = {"ready": True, "node": node, "playwright_module": str(tmp_path / "none"), "chrome_executable": "/bin/false"}  # fmt: skip
    monkeypatch.setattr(ui_proof, "probe_browser_runtime", lambda: found)
    give(conf)
    answer = sign_in.sign_in(conf, "shop")
    assert (answer.kind, worked(conf)) == ("no_browser", None)
    assert [*temp.iterdir()] == []
    # Nothing was typed, so nothing holds the next one back.
    assert sign_in.sign_in(conf, "shop").kind == "no_browser"
    found |= {"ready": False, "chrome_executable": ""}
    with pytest.raises(HarnessError) as lacks:
        sign_in.sign_in(conf, "shop")
    assert (lacks.value.code, lacks.value.detail) == ("sign_in_no_browser", {"lacks": "Chrome"})  # fmt: skip


def test_a_careless_environment_does_not_reach_the_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("DEBUG", "PWDEBUG", "NODE_OPTIONS", "SSLKEYLOGFILE", "NODE_DEBUG", "CHROME_LOG_FILE"):  # fmt: skip
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    make: Any = getattr(sign_in, "_environment")
    env = make(sign_in.Settings(":99"), tmp_path)
    assert env.keys() <= {*getattr(sign_in, "_ENV"), "TMPDIR"}
    assert (env["DISPLAY"], env["TMPDIR"], "WAYLAND_DISPLAY" in env) == (":99", str(tmp_path), False)  # fmt: skip
    assert "x" not in env.values()


@pytest.fixture(autouse=True)
def _short_queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setattr(sign_in, "QUEUE_S", 1)
    yield


def test_somebody_else_is_at_it(conf: paths.HarnessPaths, browser: Browser) -> None:
    give(conf)
    browser.answers = [IN]
    sign_in.sign_in(conf, "shop")
    [folder] = (conf.state / "sign-in").iterdir()
    with files.exclusive_lock(folder / "lock"):
        code = "import sys; from harness_core import paths, sign_in, vault; vault.who = lambda *_: vault.Who('claude','t','one','shop'); sign_in.QUEUE_S = 0.3\ntry: sign_in.sign_in(paths.resolve(), 'shop')\nexcept Exception as e: print(e.code)"  # fmt: skip
        import sys

        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, env=dict(os.environ))  # fmt: skip
    assert done.stdout.strip() == "sign_in_busy", done.stderr


@pytest.mark.parametrize("ends", ["refused", "locked", "asks_elsewhere"])
def test_another_page_at_the_same_address_is_no_new_password(
    conf: paths.HarnessPaths, browser: Browser, ends: str
) -> None:
    give(conf)
    browser.answers = [{"kind": ends, "tried": ends != "asks_elsewhere", "to": "https://codes.example"}, IN]  # fmt: skip
    assert sign_in.sign_in(conf, "shop").kind == ends
    # An agent may say that. It opens nothing that the site or the person has closed.
    vault.sort(conf, "shop", "shop", page=f"{PAGE}/other")
    if ends == "refused":
        with pytest.raises(HarnessError, match="vault_broken"):
            sign_in.sign_in(conf, "shop")
    else:
        held = "typed_before" if ends == "locked" else ends
        assert sign_in.sign_in(conf, "shop").kind == held
    assert browser.did() == ["sign-in"]
