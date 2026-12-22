"""Which secrets the daily text replaces, what it leaves alone, and whose words are whose. All secrets are invented."""

import random
import string

import pytest

from harness_core import history_rules
from harness_core.leak import Ruleset, scan_text

_R = random.Random(5)
_WORD = (
    "".join(_R.choice(string.ascii_letters + string.digits) for _ in range(11)) + "4"
)


@pytest.mark.parametrize(
    "text",
    [
        f"the password is {_WORD} for that login",
        f"password: {_WORD}!",
        f"log in with admin and {_WORD}",
        "the code is 482913",
        "482913 is the login code",
        f"Password for the gate is `{_WORD}`.",
        f"password hai {_WORD}",
        "my password is rosebud",
        f"username keeper, password {_WORD}",
        "PIN 4829",
        "the passphrase was “Tulip-time7”",
        "use " + "gh" + "p_" + "".join(_R.choices(string.ascii_letters, k=35)) + "7",
    ],
)
def test_secrets_are_replaced(text: str) -> None:
    redact = history_rules.Redactor()
    clean = redact(text)
    assert " removed]" in clean and sum(redact.counts.values()) == 1
    for secret in (_WORD, "482913", "rosebud", "4829", "Tulip-time7", "ghp" + "_"):
        assert secret not in clean


@pytest.mark.parametrize(
    "text",
    [
        "the password is required and must not be empty",
        "the password is stored hashed, the password was rejected",
        "a password field, a password reset and the login page",
        "password: ********",
        "password=$DB_PASSWORD",
        "exit code 1234, error code: 10060, status code 4040",
        "login works since 15:42 on port 8443, see docs/login.md",
        "the code is 12 lines long and the code is fine",
        "log in with the test user from tests/users.json",
        "sign in on 2026-03-10 at 10:15",
    ],
)
def test_ordinary_sentences_stay_as_they_are(text: str) -> None:
    assert history_rules.Redactor()(text) == text


def test_the_shared_rules_are_untouched() -> None:
    assert scan_text(Ruleset.local(), f"the password is {_WORD}", path="x").ok


@pytest.mark.parametrize(
    ("role", "by", "schedule", "expected"),
    [
        ("user", "user", None, "Owner"),
        ("user", None, None, "Owner"),
        ("user", "user", "s1", "Schedule"),
        ("user", "agent", None, "Brief"),
        ("user", "system", None, "System"),
        ("user", "something new", None, "System"),
        ("assistant", "user", None, "Agent"),
        ("system", None, None, "System"),
    ],
)
def test_whose_words(
    role: str, by: str | None, schedule: str | None, expected: str
) -> None:
    assert history_rules.who(role, by, schedule) == expected


def test_no_kind_is_both_read_and_left_out() -> None:
    assert not set(history_rules.ITEMS_READ) & set(history_rules.ITEMS_OUT)
    assert len(history_rules.VERSION) == 16


def test_two_secrets_in_one_text_are_counted_apart() -> None:
    redact = history_rules.Redactor()
    clean = redact(f"password is {_WORD}, and the code is 482913. Thank you.")
    assert (
        clean
        == "password is [password removed], and the code is [code removed]. Thank you."
    )
    assert redact.counts == {"password": 1, "code": 1}
