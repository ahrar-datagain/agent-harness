"""The one rule for credentials in text. Every secret here is invented and put together at run time, so that no line of
this file is itself shaped like one."""

import base64
import importlib.util
import json
import random
import re
import string
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import pytest

from harness_core import credential_text, history_known
from harness_core.leak import Ruleset, builtins

_R = random.Random(11)
_ALPHABET = string.ascii_letters + string.digits + "+/"
BODY = ["".join(_R.choices(_ALPHABET, k=64)) for _ in range(24)] + [
    "".join(_R.choices(_ALPHABET, k=37)) + "9Q=="
]
FIRST = "-----BEGIN " + "RSA PRIVATE KEY" + "-----"
LAST = "-----END " + "RSA PRIVATE KEY" + "-----"
KEY = "\n".join([FIRST, *BODY, LAST])
VALUE = "Summer" + "2026" + "!x"


def clean(text: str) -> str:
    return history_known.Redactor()(text)


def left(text: str, body: list[str] = BODY) -> int:
    """The most characters in a row that ``text`` still has of the key."""
    whole = "".join(body)
    flat = "".join(text.split()).replace("\\n", "")
    return max(
        (
            n
            for n in range(1, 65)
            for at in range(0, len(whole) - n, 8)
            if whole[at : at + n] in flat
        ),
        default=0,
    )


def lines(text: str) -> set[int]:
    """The numbers of the lines on which something was found, sure or not."""
    return {
        n
        for f in credential_text.find(text)
        for n in range(
            text.count("\n", 0, f.start) + 1,
            text.count("\n", 0, max(f.start, f.end - 1)) + 2,
        )
    }


# --- private keys ------------------------------------------------------------------------------------------------------

_OTHER = KEY.replace("RSA ", "")
_CUT = "\n".join([FIRST, *BODY[:7], BODY[7][:30]])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"here it is\n{KEY}\nthanks", "here it is\n[private key removed]\nthanks"),
        (f"{KEY}\n{_OTHER}", "[private key removed]\n[private key removed]"),
        (f"{KEY}{_OTHER}", "[private key removed][private key removed]"),
        # The message ends inside the key, or goes on after a part of it.
        (_CUT, "[private key removed]"),
        (f"{_CUT}\nThat was all I had.", "[private key removed]\nThat was all I had."),
        (
            f"{_CUT}\n\nThe step after this one needs it.",
            "[private key removed]\n\nThe step after this one needs it.",
        ),
        (f"{_CUT}\nthanks", "[private key removed]\nthanks"),
        # The first of two has no last line.
        (f"{_CUT}\n{KEY}\nend", "[private key removed]\n[private key removed]\nend"),
        # Line ends written out as letters, once and twice over, and cut there too.
        (KEY.replace("\n", "\\n"), "[private key removed]"),
        (KEY.replace("\n", "\\\\n"), "[private key removed]"),
        (_CUT.replace("\n", "\\n") + '" is it', '[private key removed]" is it'),
        (json.dumps({"key": KEY}), '{"key": "[private key removed]"}'),
        (json.dumps({"key": _CUT}), '{"key": "[private key removed]"}'),
        # Indented, quoted, numbered, and as one line, which is what becomes of a title.
        (KEY.replace("\n", "\n    "), "[private key removed]"),
        (_CUT.replace("\n", "\n    > "), "[private key removed]"),
        (
            "\n".join(f"{n:>6}\t{line}" for n, line in enumerate(_CUT.split("\n"), 1)),
            "     1\t[private key removed]",
        ),
        (" ".join(_CUT.split("\n"))[:200], "[private key removed]"),
        # An encrypted key says so in lines of its own, and a PGP key ends with a check sum.
        (
            f"{FIRST}\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0123ABCD\n\n{BODY[0]}\n{BODY[1]}\nIt asks for a word.",
            "[private key removed]\nIt asks for a word.",
        ),
        (
            f"-----BEGIN PGP PRIVATE KEY {'BLOCK'}-----\nVersion: 2\n\n{BODY[0]}\n{BODY[1]}\n=aB3d\n\nNext line.",
            "[private key removed]\n\nNext line.",
        ),
    ],
)
def test_a_private_key_goes_from_its_first_line_through_its_last(
    text: str, expected: str
) -> None:
    assert clean(text) == expected


def test_the_first_line_alone_takes_nothing_else_with_it() -> None:
    text = f"A key starts with {FIRST} and then come the lines."
    assert (
        clean(text)
        == "A key starts with [private key removed] and then come the lines."
    )
    # A reader that takes the doubtful places as well leaves out all that follows.
    assert lines(f"one\n{FIRST}\nthree\nfour") == {2, 3, 4}
    assert lines(f"one\n{KEY}\nlast") == set(range(2, 2 + len(BODY) + 2))


@pytest.mark.parametrize("cut", range(1, len(KEY), 97))
def test_a_key_that_two_messages_share_is_in_neither(cut: int) -> None:
    """Each message is cleaned by itself, so a part of a key has to be known without the other."""
    assert left(clean("Part one:\n" + KEY[:cut])) < 16
    assert left(clean(KEY[cut:] + "\nThat is the rest.")) < 16


def test_the_middle_of_a_key_is_known_without_its_edges() -> None:
    middle = "\n".join(BODY[4:9])
    assert (
        clean(f"the middle\n{middle}\nof it")
        == "the middle\n[possible key removed]\nof it"
    )
    assert clean(middle.replace("\n", "\\n")) == "[possible key removed]"


@pytest.mark.parametrize(
    "start",
    [
        "MII" + "EvQIBADANBgkqhkiG9w0BAQEFAASC",
        "MII" + "EpAIBAAKCAQEA0123456789abcdef",
        "MIG" + "HAgEAMBMGByqGSM49AgEGCCqGSM49",
        "MHc" + "CAQEEIabcdefghijklmnopqrstuvw",
        "MC4" + "CAQAwBQYDK2VwBCIEIabcdefghijk",
        "b3Blbn" + "NzaC1rZXktdjEAAAAABG5vbmUAAAA",
        "LS0tLS" + "1CRUdJTiBSU0EgUFJJVkFURSBLRVk",
    ],
)
def test_a_private_key_in_one_line_without_its_edges(start: str) -> None:
    value = start + BODY[0]
    assert clean(f"client-key-data: {value} # old") in (
        "client-key-data: [possible key removed] # old",
        "client-key-data: [possible secret removed] # old",
    )


@pytest.mark.parametrize(
    "text",
    [
        "\n".join("0123456789abcdef" * 4 for _ in range(4)),
        "internationalization responsibilities\ncharacteristically straightforwardness",
        "packages/harness/core/src/harness/core/credential/text/and/more/of/it\n" * 3,
        "=" * 64 + "\n" + "=" * 64,
        "A" * 64 + "\n" + "A" * 64,
        "ssh-ed25519 "
        + "AAAAC3NzaC1lZDI1NTE5AAAAI"
        + BODY[0][:43]
        + " writer@example.org",
    ],
)
def test_other_long_lines_are_no_key(text: str) -> None:
    assert clean(text) == text


def test_every_first_line_the_leak_rules_know_is_known_here() -> None:
    rules = Ruleset.local(classes=frozenset({"token.pem"}))
    for kind in ("", "RSA ", "EC ", "DSA ", "OPENSSH ", "ENCRYPTED "):
        text = "-----BEGIN " + kind + "PRIVATE KEY" + "-----"
        assert rules.spans(text, denylist=False)
        assert [f.kind for f in credential_text.find(text) if f.sure] == [
            "private key"
        ] * 2


# --- a credential named beside its value -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        f"the staging password is {VALUE}",
        f"**Password:** {VALUE}",
        f'password = "{VALUE}"',
        f"DB_PASSWORD={VALUE}",
        f"db_pwd: {VALUE}",
        f"api_key: {VALUE}",
        f"apikey={VALUE}",
        f"private-key: {VALUE}",
        f"access_key = {VALUE}",
        f"the deploy token was `{VALUE}`",
        f"token := {VALUE}",
        f"the client secret -> {VALUE}",
        f"pwd: {VALUE}",
        f"pass = {VALUE}",
        f"the staging pass is {VALUE}",
        f"run it with --pass={VALUE}",
        f"curl -H 'X-Api: bearer {VALUE}'",
        f"auth: {VALUE}",
        f"basic_auth={VALUE}",
        f"/start?auth=none&token={VALUE}",
        json.dumps({"key": "name", "token": VALUE}, separators=(",", ":")),
        json.dumps(json.dumps({"api_key": VALUE})),
        f"| deploy token | {VALUE} | rotates monthly |",
        f"staging password | {VALUE} | ops",
        "Connect with postgres://"
        + "svc_reader:"
        + "Xk29vQmB7tLp4Zs"
        + "@db.test:5432/app",
        "https://" + "admin:" + VALUE + "@host.test/x",
    ],
)
def test_a_value_beside_its_name_is_a_secret(line: str) -> None:
    text = f"first\n{line}\nlast"
    out = clean(text)
    assert VALUE not in out and "Xk29vQmB7tLp4Zs" not in out
    assert out.startswith("first\n") and out.endswith("\nlast") and out.count("\n") == 2
    assert lines(text) == {2}


_FENCE = "`" * 3
_NOTES = re.compile(r"\[[a-z ]+ removed\]")


@pytest.mark.parametrize(
    "text",
    [
        f"api_key:\n{VALUE}",
        f"API key:\r\n\r\n  {VALUE}\r\nand more",
        f"**Password:**\n- `{VALUE}`",
        f"The password is\n> {VALUE}.\n",
        f"Token:\n{_FENCE}text\n{VALUE}\n{_FENCE}",
        f"pwd =\n    '{VALUE}',",
        f"Das Kennwort:\n{VALUE}",
        f"contraseña: {VALUE}\nmot de passe:\n{VALUE}",
        f"passcode -> {VALUE}",
        f"| key | value |\n|---|---|\n| api_key | {VALUE} |",
        f"| Key | Note |\n|:--|--:|\n| region | north |\n| deploy token | `{VALUE}` |",
    ],
)
def test_a_value_below_its_name_or_in_its_row_is_a_secret(text: str) -> None:
    out = clean(text)
    assert VALUE not in out and _NOTES.sub(VALUE, out) == text


@pytest.mark.parametrize(
    "text",
    [
        "PIN:\n4829",
        "Your pin is\n\n**4829**\nand no other",
        "| PIN | 4829 |",
        "| PIN | 4829 1355 |",
        "| Gate | PIN |\n|---|---|\n| north | 4829 |",
    ],
)
def test_a_code_below_its_name_or_in_a_table(text: str) -> None:
    assert "4829" not in clean(text) and " removed]" in clean(text)


@pytest.mark.parametrize(
    "words",
    [
        f"{VALUE} north bed",
        f"north bed {VALUE}",
        "correct horse battery staple",
        "Tulips by the barn",
    ],
)
@pytest.mark.parametrize("marks", ['""', "''", "“”", "``", ("\\" + '"') * 2])
def test_a_password_of_several_words_goes_whole(words: str, marks: str) -> None:
    half = len(marks) // 2
    before, after = f"the password is {marks[:half]}", f"{marks[half:]} for now"
    out = clean(before + words + after)
    assert out.startswith(before + "[") and out.endswith("]" + after)
    assert out.count(" removed]") == 1


@pytest.mark.parametrize(
    "text",
    [
        "please login as kim@seed.example today",
        "sign in with kim.b+shed@mail.seed.example, then reload",
        "ssh login root@192.0.2.4",
        "login on Python3.15 and node-v26.1.0",
        "The password is case sensitive.",
        "passwords are case-sensitive, the password is case-insensitive",
        'password: "must be at least 8 characters"',
        "password: 'Please enter your password'",
        'the password is "not set yet"',
        "Password:\nUsername:\n",
        "Tokens:\n128000 in, 4096 out",
        f"Token:\n{VALUE} is the tag of a build",
        "exit code:\n1234",
        "Code:\n4829 lines",
        "| code | 4829 |",
        "| key | value |\n|---|---|\n| region | north-2026a |",
        "The password is UTF-8 encoded.",
        "the password is Unicode, not ASCII",
        "password is base64-encoded before it is sent",
        "the password is argon2id hashed (see below)",
        "the code 200 404 pages",
        "the code is 482 913 555 777",
        "code: 200 of 482 913 beds",
        "exit code: 100 200",
        "the code is 12 of 482 lines",
    ],
)
def test_addresses_versions_and_descriptions_stay(text: str) -> None:
    assert clean(text) == text


def test_an_address_said_to_be_the_password_goes() -> None:
    for text in ("password: kim@seed.example", "the password is kim@seed.example"):
        assert "seed.example" not in clean(text)
    out = clean(f"login kim@seed.example {VALUE}")
    assert out == "login kim@seed.example [possible password removed]"


@pytest.mark.parametrize(
    "line",
    [
        "The token is expired, so ask for another.",
        "pass: 12, fail: 0",
        "pass: all of them, 12 of 12",
        "pass: 3f9a1c7e2b40, the commit that was tested",
        "pass = run-20261222a, fail = run-20261221b",
        "PASS: 10:15:02.118 to 10:15:09.441",
        "idempotency_key: 0b9d1c52-77aa-4e1f-9c03-5d2f8a6b7c1e",
        "key: 0b9d1c52-77aa-4e1f-9c03-5d2f8a6b7c1e",
        "| key | 3f9a1c7e2b40 |",
        "reset_password=?nextpage",
        "token: claude-opus-5-6",
        "the code 48291355512 belongs to a case",
        "PASS=1234 FAIL=2",
        "The key is missing from the answer.",
        "The key: value pairs are sorted.",
        "auth: none, then auth: basic",
        "auth=required is the default",
        "The secret is stored in the vault.",
        "tokens: 128000 in, 4096 out",
        "token budget = 200k per run",
        "| token count | 1,234,567 | claude-opus-5-6 |",
        "| Model | Tokens |\n|---|---|\n| claude-opus-5-6 | 128,000 |",
        "| key | gpt-6.3-astra | xhigh |",
        "primary_key = order_id, cache_key: user:42",
        "key = f'{tenant}:{item}'",
        "token = response.json()['access']",
        "the bearer token is missing",
        "Bearer authentication is off",
        "credentials: include",
        "password: ${DB_PASSWORD}",
        "The api key is <your-key-here>",
    ],
)
def test_what_agents_write_all_day_stays_as_it_is(line: str) -> None:
    assert clean(line) == line


@pytest.mark.parametrize(
    ("line", "doubtful"),
    [
        ("The token is expired.", True),
        ("auth: enabled later", True),
        ("| deploy token | rotates monthly |", True),
        ("the key point is to batch", False),
        ("Rotate the token monthly.", False),
        ("the tests pass on main", False),
        ("pass --quiet to hide the banner", False),
        ("a bypass: never", False),
        ("the auth flow uses cookies", False),
        ("OAuth: enabled later", False),
        ("it is sent as a bearer.", False),
        ("cache_key: order_id", False),
        ("monkey: business", False),
        ("| token | ok |", False),
        ("| token | ------ | :----: |", False),
        ("grep -c token notes.md | sort", False),
        ("| pin | board nine |", False),
        ("Token:\nsunflower\nand more", True),
        ("Token:\nsee the vault", False),
    ],
)
def test_a_doubtful_place_is_named_and_never_called_sure(
    line: str, doubtful: bool
) -> None:
    assert [f.sure for f in credential_text.find(line)] == [False] * doubtful


def test_the_rows_under_a_heading_that_names_a_credential() -> None:
    text = "\n".join(
        [
            "Where each service signs in:",
            "| Service | Owner | Token |",
            "|---|---|---|",
            f"| billing | ops | `{VALUE}` |",
            "| search | ops-team-2026a | none yet |",
            "",
            "| after | the table |",
        ]
    )
    assert lines(text) == {4, 5}
    assert clean(text) == text.replace(VALUE, "[possible secret removed]")


def test_every_name_in_a_table_has_its_own_value() -> None:
    other = "Zk39" + "fjQ2xW"
    row = f"| user token | {VALUE} | admin secret | {other} |"
    heading = (
        f"| Token | Used by | Secret |\n|---|---|---|\n| {VALUE} | billing | {other} |"
    )
    for text in (row, heading):
        assert clean(text) == text.replace(VALUE, "[possible secret removed]").replace(
            other, "[possible secret removed]"
        )


@pytest.mark.parametrize(
    ("before", "kind"),
    [
        ("pass: ", "possible secret"),
        ("my password is ", "password"),
        ("DB_PASS=", "possible secret"),
        ("log in with ", "possible password"),
        ("log in with " + "keeper and " * 4, "possible password"),
    ],
)
def test_a_value_longer_than_any_limit_goes_whole(before: str, kind: str) -> None:
    value = "".join(_R.choices(string.ascii_letters + string.digits, k=9000)) + "7"
    assert clean(f"{before}{value} and more") == f"{before}[{kind} removed] and more"


def test_places_agree_where_a_letter_grows_in_small_letters() -> None:
    assert (
        clean(f"İİİ the token is {VALUE} now")
        == "İİİ the token is [possible secret removed] now"
    )


@pytest.mark.parametrize(
    ("before", "code", "after"),
    [
        ("the code is ", "482 913", ""),
        ("Your login code: ", "482-913", " and no other"),
        ("PIN = ", "4829 1355", "."),
        ("the otp is **", "48 29 13", "**"),
        ("code: ", "482 913 555", "\n"),
        ("Code:\n", "482 913", "\nThen go on."),
        ("", "482 913", " is your login code"),
    ],
)
def test_a_code_in_groups_goes(before: str, code: str, after: str) -> None:
    assert clean(before + code + after) == f"{before}[code removed]{after}"


@pytest.mark.parametrize(
    "value", ["Argon2id!", "ShA256!", "Unicode!", "UTF-8", "base64"]
)
@pytest.mark.parametrize(
    "before",
    ["password = ", "password: ", 'the password => "'],
)
def test_behind_a_sign_the_name_of_an_encoding_is_a_password(
    before: str, value: str
) -> None:
    assert value.rstrip("!") not in clean(f"{before}{value}")


@pytest.mark.parametrize(
    ("before", "value"),
    [
        ("the password is: ", "tulipfield"),
        ("the password was : ", "tulipfield"),
        ("Das Passwort ist: ", "tulipfield"),
        ("my password is:\n", "Tulip-4821x"),
        ("the api key is: ", "Tulip4821Field7730"),
    ],
)
def test_a_sign_can_follow_the_word_is(before: str, value: str) -> None:
    text = clean(f"{before}{value}\nThen go on.")
    assert value not in text and text.endswith("Then go on.")


@pytest.mark.parametrize(
    "text",
    [
        "the password is: case sensitive",
        "The password is: not stored",
        "the password is: at least 8 characters",
        "what the token is: a word",
        "the key is: ask first",
    ],
)
def test_an_explanation_after_the_word_is_stays(text: str) -> None:
    assert clean(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "the password is Argon2id!",
        "the password is UTF-8, see below",
        "password: case-sensitive",
        "Password = case insensitive.",
    ],
)
def test_words_that_describe_a_password_stay(text: str) -> None:
    assert clean(text) == text


@pytest.mark.parametrize("value", ["unicode!x9", "UTF-8tulip", "hex#4829", "ascii-Q7"])
def test_a_password_that_begins_like_a_description_goes(value: str) -> None:
    assert value not in clean(f"the password is {value} for now")


# --- the rule as a whole -----------------------------------------------------------------------------------------------

_SAID = [
    KEY,
    _CUT,
    "\n".join(BODY[2:6]),
    f"password is {VALUE}",
    "login " + "x7" * 28 + " a1b2c3d4e5",
    f"api_key={VALUE}",
    "the code is 482913",
    "the code is 482 913",
    "482913 is the login code",
    "use " + "gh" + "p_" + "".join(_R.choices(string.ascii_letters, k=35)) + "7",
    f"| token | {VALUE} |",
    "sign in with keeper and Tulip-time7",
    "commit a1b2c3d4e5 is in",
    "The token is expired.",
    f"api_key:\n{VALUE}",
    'the password is "correct horse battery staple"',
    "PIN:\n4829",
    f"| key | value |\n|---|---|\n| api_key | {VALUE} |",
    "Token:",
]


def test_cleaning_again_changes_nothing() -> None:
    order = random.Random(3)
    for _ in range(1500):
        said = [order.choice(_SAID) for _ in range(order.randint(1, 5))]
        once = clean(order.choice(["\n", " ", ", ", "\\n"]).join(said))
        assert clean(once) == once
    for kind in {f.kind for text in _SAID for f in credential_text.find(text)}:
        assert credential_text.find(f"password is {credential_text.note(kind)}") == []


def test_what_was_read_before_changes_nothing() -> None:
    used = history_known.Redactor()
    for text in _SAID:
        used(text)
    assert [used(text) for text in _SAID] == [clean(text) for text in _SAID]


@pytest.mark.parametrize("part", range(3))
def test_a_long_line_takes_no_longer_than_its_length_asks(part: int) -> None:
    """Each shape on one line of 400,000 characters. With one search that starts again at every place it takes hours, so
    this runs beside the test and is ended."""
    code = """
import random, string, sys
from pathlib import Path
from harness_core import history_known
look = history_known.Redactor(history_known.Known(Path("nowhere.json"))).spans
r, n = random.Random(1), 400_000
url = string.ascii_letters + string.digits + "-_"
first = "-----BEGIN " + "PRIVATE KEY-----"
part = slice(int(sys.argv[1]), None, 3)
for piece in ("a-", "word ", "key=", "key: abcdef ", "code ", "login ", first, first + " " + "aB3" * 20 + r"\\n", "-", "|key",
              "1", "passw", "password is ", "aB3" * 21 + r"\\n", "abcdefghijklmnopq " + first.replace("BEGIN", "END"),
              "password ", "pw ", "password (x) ", "curl x ", "curl -u a:", "--pass ", "API Key\\n", "a a a password\\n",
              "cookie: x ", "x Ab1!xyzq is the password ", "password Ab1!xyzq hai ", "postgres://a:" + "b@" * 60, "http://a:b", "secret key",
              "token:\\n", "pin is\\n\\n", "password=Ab1!xyzq ", "curl -u a:Ab1!xyzq ", "sftp://a:b#" + "c@" * 60, "sftp://a:b@c." + "d." * 60 + "!", "password is 'a b", "password is\\n> ", "| pin | 4829 |\\n", "| key |\\n|---|\\n", "login a@b.c.d ")[part]:
    look(piece * (n // len(piece)))
for start, rest in (("key", " "), ("password", "'"), ("aB3" * 6, "\\\\"), ("token=", "aB3"))[part]:
    look(start + rest * (n // len(rest)))
for chars in (url, url[:-2] + "+/")[part]:
    look("".join(r.choices(chars, k=n)))
"""
    subprocess.run([sys.executable, "-c", code, str(part)], check=True, timeout=240)


# --- as people type them -----------------------------------------------------------------------------------------------

_HEX = "3f9a1c7e2b408a1d" * 2


_AS_TYPED = [
    "postgres://app:{}@db.example.com/prod",
    "sftp://kim:{}@files.example.com/up",
    "ldap://kim:{}@people.example.com",
    "password: ${}",
    "the password is %{}",
    "curl -u kim:{} https://a.example",
    "curl -s --user 'kim:{}' https://a.example",
    "mysql -u root -p{} seeds",
    "mysql -h box -u root -p '{}' seeds",
    "sshpass -p '{}' ssh kim@box",
    "docker login -u kim -p {} box.example",
    "redis-cli -h box -a {} ping",
    "psql --password={} seeds",
    'curl -H "Authorization: Token {}" https://a.example',
    'curl -H "Authorization: ApiKey {}" https://a.example',
    'curl -H "Cookie: lang=en; session_id={}" https://a.example',
    "Email\nkim@example.com\nPassword\n{}\nSign in",
    "Client Secret\n\n{}\nRotate",
    "**API key (staging)**\n`{}`",
    "{} is the password",
    "'{}' is my new staging password",
    "try {} as the password",
    "staging ka password {} hai",
    "password `{}` rakha hai",
    "pw: {}",
    "root pw = {}",
    "Password (staging): {}",
    "Admin password - {}",
    "ADMIN_PW={}",
    "DB_PASS={}",
]
# Nothing but the words around it says that this is one.
_GUESSED = [
    "Use {} to log in.",
    "try {} for login",
    "log in with {} please",
    "the login is kim and {}",
    "credentials kim {}",
]


@pytest.mark.parametrize("line", [*_AS_TYPED, *_GUESSED])
def test_a_password_goes_in_the_forms_in_which_people_type_it(line: str) -> None:
    for value in (VALUE, "P@ss" + "w0rd!2026"):
        done = clean(line.format(value))
        if value == VALUE or not re.search("(?i)token|key|secret|cookie", line):
            # A token has eight letters and digits in a row. Not every password has.
            assert value[-8:] not in done and "removed]" in done, line


@pytest.mark.parametrize(
    ("before", "password", "after"),
    [
        ("postgres://app:", "P@ssw0rd!2026", "@db.prod.example:5432/prod"),
        ("postgres://app:", "P@ss@w0rd!2026", "@db.prod.example:5432/prod"),
        ("postgres://app:", "P@ss,w0rd!2026", "@db.prod.example:5432/prod"),
        ("postgres://app:", "P@ss:w0rd!2026", "@db.prod.example/prod?by=kim@a.example"),
        ("smtp://kim@a.example:", VALUE, "@smtp.a.example:587"),
        ("mongodb+srv://kim:", "Rq@2xTulip", "@one.example,two.example/beds"),
        ("ldaps://cn=kim,dc=a:", "Rq@2xTulip", "@people.example"),
        # Any sign can be in it, whatever the scheme is.
        ("sftp://kim:", "Rq#2xTulip!", "@files.example/up"),
        ("ldap://kim:", "Rq(2)xTulip", "@people.example"),
        ("imap://kim@a.example:", "Rq?2xTulip", "@mail.example:993"),
        ("postgres://app:", "P@ss?w0rd!2026", "@db.prod.example:5432/prod"),
        ("postgres://app:", "P@ss#w0rd!2026", "@db.prod.example/prod"),
        ("postgres://app:", "P@ss{w0rd}[2026]", "@localhost:5432/prod"),
        ("postgres://app:", "P@ssw0rd!2026", "@[2001:db8::1]:5432/db"),
        ("postgres://app:", "Rq2x!Tulip", "@db:5432/prod"),
        ("see postgres://app:", "Rq2x!Tulip", "@db.example."),
    ],
)
def test_a_password_in_an_address_goes_up_to_its_host(
    tmp_path: Path, before: str, password: str, after: str
) -> None:
    known = history_known.Known(tmp_path / "known.json")
    done = history_known.Redactor(known)(before + password + after)
    assert done.endswith("[dsn secret removed]" + after[1:]) and password not in done
    assert not any(part in done for part in re.split("[@,:]", password) if part)
    known.use()
    assert known.clean(f"use {password} ok") == "use [password removed] ok"


@pytest.mark.parametrize(
    "password",
    [
        "P§ss.word#2026",
        "P§ss.word?2026",
        "P§ss.word|2026",
        "P§localhost#2026",
        "P§db:5432#2026",
        "Admin!99§a.b#123",
        "K7tulip!§my.box,x9",
        "Rq2!§my.tulip)(x9",
    ],
)
def test_no_piece_of_a_password_is_left_that_looks_like_a_host(password: str) -> None:
    """It is hidden up to the last ``@`` before a host. Where it ends is not certain then, so it is not remembered."""
    text = f"see postgres://app:{password}§db.example:5432/beds".replace("§", "@")
    assert clean(text) == "see [dsn secret removed]db.example:5432/beds"
    assert not _remembered(text)


@pytest.mark.parametrize("sign", [",", ";", ";mail=", "|"])
def test_the_password_of_an_address_ends_before_what_follows_its_host(
    sign: str, tmp_path: Path
) -> None:
    """An e-mail address right behind it has an ``@`` too. Both are hidden, and only the password is remembered."""
    known = history_known.Known(tmp_path / "known.json")
    text = f"postgres://app:P§ssw0rd!2026§db.example:5432{sign}kim§a.example"
    text = text.replace("§", "@")
    assert "w0rd" not in history_known.Redactor(known)(text)
    assert known.use() == {"P@ss" + "w0rd!2026"}


@pytest.mark.parametrize(
    "line",
    [
        "https://a.example/x?mail=kim@a.example",
        "https://a.example:8080/x@2",
        "ldap://people.example?at=10:30&mail=kim@a.example",
        "sftp://kim:${SFTP_PASS}@files.example/up",
        "sftp://kim:$SFTP_PASS_1@files.example/up",
        "postgres://kim:%DB_PASS_1%@db.example:5432/app",
        "docker://seeds:3.19@sha256:0123",
        "see https://a.example: write to kim@a.example",
    ],
)
def test_an_address_without_a_password_stays(line: str) -> None:
    assert clean(line) == line


@pytest.mark.parametrize(
    ("before", "password", "after"),
    [
        ('curl -u "kim:', "P@ss,w0rd!2026", '" https://a.example'),
        ("curl -u kim:", "P@ss,w0rd!2026", " https://a.example"),
        ('sshpass -p "', "P@ss(w0rd)2026", '" ssh kim@box'),
        ("sshpass -p '", "Rq;2[x]!tulip)", "' ssh kim@box"),
        ("mysql -u root -p'", "Rq{2}|tulip!", "' beds"),
        ('DB_PASSWORD="', "P@ss,w0rd!2026", '"'),
        ("DB_PASSWORD=", "P@ss,w0rd!2026", "\n"),
        ("db_pass='", "Rq2,(tulip)", "'"),
        ('password: "', "Ab1!cd2)", '", "user": "kim"'),
        ("the password is `", "P@ss{2026}", "` for now"),
        # Only the sentence says so. It has neither a digit nor a sign.
        ("the password is '", "tulipfield.)", "' for now"),
    ],
)
def test_a_comma_or_a_bracket_ends_no_password(
    before: str, password: str, after: str
) -> None:
    done = clean(before + password + after)
    assert done.startswith(before + "[") and done.endswith(" removed]" + after)


_FOLLOWS = [
    *["</tmp/x.sql", ">/tmp/x.sql", ";run_x", "|my_tool", ",other_val", "(bed_1)"],
    *[
        "&&echo_x",
        ",/v1",
        ";echo x",
        "|head -5",
        ")",
        "}",
        "`",
        "'",
        '"',
        "\\n",
        "<br>",
    ],
]


@pytest.mark.parametrize("follows", _FOLLOWS)
@pytest.mark.parametrize(
    "before",
    [
        "mysql -u root -p",
        "redis-cli -a ",
        "sshpass -p ",
        "curl -u kim:",
        "wget --password ",
    ]
    + ["docker login -u kim -p ", "psql --password=", "DB_PASSWORD=", "admin_pw="]
    + ["https://hooks.slack.com/services/T01234567/B01234567/"],
)
def test_what_follows_without_a_blank_opens_no_password(
    before: str, follows: str
) -> None:
    for value in (VALUE, "Rq2x!Tulip7", "X7k9mP2vQ8nR4wL1zC3bF6dA"):
        assert value not in clean(before + value + follows), value


def test_what_follows_a_value_never_uncovers_it() -> None:
    """A password is read as far as it can go: up to its closing quote, over a comma, up to the last "@". A value that is
    hidden by itself has to be hidden with anything behind it, also with one or two more lines."""
    order = random.Random(28)
    # These have to stand alone, or something has to stand behind them, as the host in an address.
    alone = ("labels", "tables", "before", "near", "codes", "keys", "token.pem")
    lines = [
        line
        for rule, both in _DECIDED.items()
        for line in (*both[0], *both[1])
        if rule not in alone
        and re.search("<(?:pw|token)>(?!§)", line)
        and "\n" not in line
    ]
    signs = [",user=kim", "@a.example", "#", "?x", ":", "="]
    texts = [(line, end) for line in lines for end in (*_FOLLOWS, *signs)]
    texts += [
        (order.choice(lines), order.choice(_FOLLOWS) + _filled(order.choice(lines)))
        for _ in range(3000)
    ]
    open_ones: list[str] = []
    for line, end in texts:
        value = _TOKEN if "<token>" in line else VALUE
        text = re.sub("(<(?:pw|token)>).*", lambda m: m[1] + end, line, flags=re.S)
        place = text.index("<")
        text = _filled(text)
        spans = history_known.Redactor().spans(text)
        if not any(a <= place and place + len(value) <= b for a, b, _ in spans):
            open_ones.append(text)
    assert open_ones == []


def test_a_quote_that_nobody_closed_takes_no_prose() -> None:
    prose = "and then the beds were dug one after the other " * 4
    for before in ('password: "', 'the password is "', 'DB_PASSWORD="', 'token: "'):
        value = _TOKEN if "token" in before else VALUE
        done = clean(f'{before}{value} {prose}"other"')
        assert value not in done and done.endswith(f' {prose}"other"')


@pytest.mark.parametrize("one", ["pwd", "Kennwort", "contraseña", "mot de passe"])
@pytest.mark.parametrize("two", ["password", "passphrase", "pwd", "Kennwort"])
def test_each_name_in_a_line_is_looked_at(one: str, two: str) -> None:
    """At once, whichever of them stands first. Both values are only told by the sentence."""
    text = f"the {one} is tulipfield and the {two} is gardenfork now"
    found = {text[f.start : f.end] for f in credential_text.find(text) if f.sure}
    assert found == {"tulipfield", "gardenfork"}


def test_a_name_inside_of_a_long_value_is_looked_at_too() -> None:
    """The first value goes on over the comma, as far as the quote. The second one begins there."""
    for first in ("P@ss", "a1!b2c", VALUE):
        for name in ("myPASSWORD", "x_PASSWORD", "password", "db_pass"):
            done = clean(f'DB_PASSWORD={first},{name}:"Rq7!xTulip" there')
            assert "Tulip" not in done and (first == "P@ss" or first not in done), done


def test_what_is_all_letters_and_digits_goes_where_its_name_says_enough() -> None:
    for name in ("ENCRYPTION_KEY=", "signing key: ", "SECRET_KEY=", "master_key: "):
        assert _HEX not in clean(name + _HEX), name
    assert "rosebud2026" not in clean("DB_PASS=" + "rosebud2026")
    for text in (
        "TOTP: 482913",
        "Your verification code\n849 201\nIt expires",
        "Code\n482913",
        "The 6-digit code\n482913",
        "password: $Summer2026",
        "password: %Summer2026",
    ):
        assert clean(text) != text
    hook = (
        "https://hooks.slack.com/services/"
        + "T01234567/B01234567/X7k9mP2vQ8nR4wL1zC3bF6dA"
    )
    assert "X7k9" not in clean(hook)


@pytest.mark.parametrize(
    "line",
    [
        "password: ${DB_PASSWORD}",
        "password: $DB_PASSWORD",
        "password: %s",
        "password: $Password",
        "password: $env:DB_PASSWORD",
        "password: $config.db.password",
        "password: $(cat box.txt)",
        "password: %DB_PASSWORD%",
        "password: %(db_password)s",
        "curl -u kim:$TOKEN https://a.example",
        'curl -u "$USER:$PASS" https://a.example',
        "mysql -u root -p seeds",
        "sshpass -p $PASS ssh kim@box",
        "ssh -p 2222 kim@box",
        "docker run -p 8080:80 seeds",
        "tar -a -cf out.tar in",
        "git@github.com:kim/seeds.git",
        "https://a.example/x@2026/list",
        "key: " + _HEX,
        "the pass: 3f9a1c7e is green",
        "commit 3f9a1c7e2b40 is the first one",
        "Password\nmust have eight characters",
        "Token\nbudget for this run",
        "Code\nreview is next",
        "Error code\n10060",
        "Status code\n4040",
        "Exit code\n1234",
        "Zip code\n90210",
        "Lines of code\n3494",
        "Source code\n3494",
        "## Checking the code\n4096",
        "Password\nArgon2id!",
        "Password\nOAuth2",
        "Use OAuth2 to log in.",
        "Argon2id is the password hash",
        "OAuth2 is the password flow",
        "API key\nrotation-policy.md",
        "use the button to log in",
        "use kim@example.com to log in",
        "the field is the password",
        "Use plan-v2 to sign off",
        "password field hai",
        "the pw module",
        "Password - at least eight characters",
        "password (optional): text",
        "database password (seeds, .env): rotate it today",
        "passwords are `$2b$12` (cost 12)",
        "password: $argon2id$v=19",
        "lines of code: 3494",
        "cookie: session cookies are cleared",
    ],
)
def test_what_only_looks_like_these_forms_stays(line: str) -> None:
    assert clean(line) == line


# --- what a reader may look for elsewhere ------------------------------------------------------------------------------

_TOKEN = "".join(_R.choices(string.ascii_letters + string.digits, k=22)) + "a7"
_JWT = ".".join(
    base64.urlsafe_b64encode(part.encode()).decode().rstrip("=")
    for part in ('{"alg":"HS256"}', '{"sub":"kim"}', _TOKEN)
)

# Every rule that hides, by the name it has in the program: the lines whose value is remembered, and those in which it is
# hidden and no more. <pw> and <token> are such that nothing but the place decides, and § stands for @.
_DECIDED: dict[str, tuple[list[str], list[str]]] = {
    "keys": ([], [KEY, _CUT, BODY[0] + "," + BODY[1], "LS0tLS1C" + "RUdJTi" + BODY[2]]),
    # What has a form of its own is found by it wherever it stands. Nobody has to remember it.
    "token.prefixed": ([], ["use kim" + "_live_<token>"]),
    "token.anthropic": ([], ["use s" + "k-ant-<token>"]),
    "token.openai": ([], ["use s" + "k-proj-<token>"]),
    "token.github": ([], ["use gh" + "p_TOKENx7<token>"]),
    "token.aws": ([], ["use AK" + "IA" + "Q7XW2RT9" * 2]),
    "token.slack": ([], ["use xo" + "xb-<token>"]),
    "token.stripe": ([], ["use s" + "k_live_<token>"]),
    "token.google": ([], ["use AI" + "za" + (_TOKEN * 2)[:35]]),
    "token.brave": ([], ["use BS" + "A<token>"]),
    "token.pem": ([], [FIRST]),
    "token.jwt": ([], [f"use {_JWT}"]),
    "token.generic": (
        ["api_key = '<token>'", "Authorization: Bearer <token>", "bearer <token>"],
        ["api_key => '<token>'"],
    ),
    "token.dsn": (
        ["postgres://kim:<pw>§db.example/x"],
        [
            "postgres://kim:<pw>§db",
            "https://a.example:8080?to=Dev§b.example",
            "https://a.example:443?pkg=§seeds",
        ],
    ),
    "addresses": (
        ["sftp://kim:<pw>§files.example/up"],
        ["https://a.example:8443,Kim_1§b.example", "sftp://a.example:22;Kim_1§b.co"],
    ),
    "stated": (
        [
            "password: <pw>",
            "the password is <pw>",
            "the password was: '<pw>'",
            "pwd = <pw>",
        ]
        + ["Password hai <pw>", '{"password": "<pw>", "user": "kim"}']
        + [
            "der Kennwort ist <pw>",
            "le mot de passe est <pw>",
            "/start?password=<pw>&user=kim",
            "passphrase := <pw>",
        ],
        ["send the password to <pw>", "password -> <pw>", "password => <pw>"]
        + ["password - <pw>", "password (staging): <pw>", "password is now <pw>"]
        + ["the password for the box is <pw>", "if password == <pw>", "pw: <pw>"]
        + [
            "password change: use password to <pw>",
        ],
    ),
    "before": (
        [],
        ["<pw> is the password", "use <pw> as my password", "password <pw> hai"]
        + ["use <pw> to log in"],
    ),
    "near": ([], ["the login is kim and <pw>", "credentials kim <pw>"]),
    "codes": ([], ["the code is 482913"]),
    "beside": (
        [
            "**Password:** `<pw>`",
            "api_key: <token>",
            "token=<token>",
            "the deploy key is <token>",
            "DB_PASS=<pw>",
            "DB_PASSWORD=<pw>",
        ]
        + [
            "ADMIN_PW=<pw>",
            "db_pass=<pw>",
            "admin_pw: <pw>",
            'secret: "<token>"',
            "&token=<token>&x=1",
            "password=<pw>",
        ],
        [
            "api_key: <pw>",
            "1password: <pw>",
            "public_key: <token>",
            "the public key is <token>",
        ]
        + ["pass: <pw>", "auth: <token>", "credentials: <token>", "token -> <token>"]
        + ["API key:\n<token>", "password is\n<pw>", "token (staging): <token>"],
    ),
    "labels": ([], ["Password\n<pw>", "## Password\n<pw>", "Client Secret\n\n<token>"]),
    "tables": (
        [],
        [
            "| password | <pw> | ops",
            "| Password |\n|---|\n| <pw> |",
            "| token | <token> |",
        ],
    ),
    "flags": (["sshpass -p <pw> ssh box"], ["run --pass <pw>"]),
    "flags curl": (["curl -u kim:<pw> a.co", "curl --user 'kim:<pw>' a.co"], []),
    "flags wget": (["wget --http-password=<pw> a.co"], ["wget --password <pw> a.co"]),
    "flags mysql": (
        ["mysql -u root -p<pw> seeds", "mysqldump -p'<pw>' seeds"],
        # It asks for the password, and this is the database.
        ["mysql -u root -p <pw>"],
    ),
    "flags mariadb": (["mariadb -u root -p<pw> seeds"], ["mariadb -p <pw>"]),
    "flags sshpass": (["sshpass -p '<pw>' ssh box", "sshpass -p<pw> ssh box"], []),
    "flags docker": (["docker login -u kim -p <pw> box"], []),
    "flags redis-cli": (["redis-cli -h box -a <pw> ping"], []),
    "flags --pass": (
        ["psql --password=<pw>"],
        ["run --pass <pw>", "run --password <pw>"],
    ),
    "flags hooks.slack.com": (
        [],
        ["https://hooks.slack.com/services/" + "T01234567/B01234567/<token>"],
    ),
    "beside secret": (["client_secret=<token>"], ["secrets: <token>"]),
    "beside token": (["the token was `<token>`"], ["tokens: <token>"]),
    "beside credential": ([], ["credential: <token>"]),
    "beside pass": (["passcode: <pw>"], ["password_hash: <pw>", "pass = <pw>"]),
    "beside kennwort": (["Das Kennwort: <pw>"], ["Das Kennwort -> <pw>"]),
    "beside contrase": (["la contraseña: <pw>"], ["la contraseña → <pw>"]),
    "beside mot de passe": (["le mot de passe = <pw>"], ["mot de passe -> <pw>"]),
    "beside pwd": (["pwd: <pw>"], ["pwd -> <pw>"]),
    "beside pw": ([], ["root pw = <pw>"]),
    "beside key": (["signing key: <token>"], ["signing key -> <token>"]),
    "beside auth": ([], ["basic_auth=<token>"]),
    "beside bearer": (["-H 'X: bearer <token>'"], ["bearer <token>…"]),
    "beside authorization": (["Authorization: ApiKey <token>"], []),
    "beside cookie": ([], ["Cookie: lang=en; session_id=<token>"]),
}


def _filled(line: str) -> str:
    return line.replace("<pw>", VALUE).replace("<token>", _TOKEN).replace("§", "@")


def _remembered(text: str) -> set[str]:
    known = history_known.Known(Path("nowhere.json"))
    history_known.Redactor(known)(text)
    return {*known.use()}


def _finders() -> dict[str, Callable[[str], object]]:
    """Every rule that hides, by its name, as the program has them at this moment."""
    inner = vars(credential_text)
    commands, names = inner["_FLAGS"], inner["_BESIDE"]
    shared = Ruleset.local(classes=frozenset(builtins.TOKEN_CLASSES))

    def of_class(name: str) -> Callable[[str], object]:
        spans = shared.spans
        return lambda text: [1 for *_, c in spans(text, denylist=False) if c == name]

    def keys(text: str) -> object:
        return list(inner["_keys"](text))

    def of_shape(name: str) -> Callable[[str], object]:
        shape = credential_text.SHAPES[name]
        return lambda text: [f for f in shape(text, text.lower()) if f.sure]

    return (
        {"keys": keys}
        | {name: of_class(name) for name in builtins.TOKEN_CLASSES}
        | {name: of_shape(name) for name in credential_text.SHAPES}
        | {f"flags {word}": shape.search for word, shape in commands.items()}
        | {f"beside {stem}": shape.search for stem, shape in names.items()}
    )


def test_somebody_has_decided_for_every_rule_whether_it_teaches() -> None:
    """A wrong hit costs one word in one message. Remembered, it takes that word out of the whole archive. So whoever adds
    a rule that hides has to say here in which lines it is remembered, and in which it is not."""
    assert _finders().keys() == _DECIDED.keys()


@pytest.mark.parametrize("rule", _DECIDED)
def test_only_what_is_on_the_list_is_remembered(rule: str) -> None:
    finds = _finders()[rule]
    remembered, hidden = _DECIDED[rule]
    assert remembered or hidden
    for line in (*remembered, *hidden):
        text = _filled(line)
        assert finds(text), f"{rule} does not find {line}"
        assert clean(text) != text, line
        value = _TOKEN if "<token>" in line else VALUE
        assert _remembered(text) == ({value} if line in remembered else set()), line


def test_a_new_rule_that_hides_teaches_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def everything(text: str, _: str) -> Iterator[credential_text.Found]:
        for word in re.finditer(r"\S+", text):
            yield credential_text.Found(*word.span(), "password", True)

    monkeypatch.setitem(
        cast(dict[str, object], credential_text.SHAPES), "new", everything
    )
    text = _filled("<pw> and <token> stand here, password -> <pw>")
    assert VALUE not in clean(text) and not _remembered(text)
    assert _finders().keys() != _DECIDED.keys()


_NAMES = """1Password KeePass2 AuthV2Service OAuth2Client TestCase123 Default123 Page2Wrapper Release-2026 PostgreSQL16
Garden2026 Db1.internal OAuth2ClientCredentials AuthV2ServiceFactory packages/Core2/src/OAuth2Client Llama3Instruct8B
Production! Tulip-4821-Garden Müller2026 Büro2026 Straße2026 Prüfung26 Größe2026 Übung12 Сад2026Tulip""".split()


@pytest.mark.parametrize(
    "value",
    [*_NAMES, "$DB_PASS_1", "%DB_PASS_1%", "${Db2.Pass!}", "{{Db2.Pass!}}"]
    + ["Settings2.pass_word()", "OAuth2Token(client!)", "Config2[Pass!]", "xX*-*.*_x"]
    + ["env.fetch('DB_PASS_1')", "vault.read('secret/v2')", "jwt.encode(payload,K2)"]
    + [
        "[YOUR_PASS_1]",
        "(CHANGE_ME_1)",
        "[INSERT_API_KEY_1]",
        "(Admin,1)",
        "(Cfg_V2)[0]",
    ]
    + [
        "req.body?.pwdV2",
        "config?.auth?.apiKeyV2",
        "config!.dbPass1",
        "env!.STRIPE_KEY_V2",
    ]
    + ["cfg.auth.apiKeyV2", "x??Default1", "!is_valid_V2", "--host=Db1.internal"]
    + ["prefix_${DB_PASS}", "app_{{DB_PASS_1}}", "env:$DB_PASS_1", "vault:$(cat Box2)"]
    + [
        "beds/Kq7x9/Zz4Rw8Tq.toml",
        "#/schemas/Password2",
        "&dbPass1",
        "sha256:Ab4RqF56xKtu7890Zz",
    ]
    + ["[A-Za-z0-9]{8,}", "^[A-Za-z0-9!@#]{8,}$", "--tls=V1.2!", "x%DB_PASS_1%"],
)
def test_neither_a_name_nor_a_placeholder_nor_code_is_remembered(value: str) -> None:
    """Wherever it stands. Where a rule hides it, it stays hidden."""
    places = {line for lines, _ in _DECIDED.values() for line in lines}
    for line in places:
        if "://" in line and re.search(r"\w[(\[]", value):
            # In an address a bracket can only belong to the password.
            continue
        text = line.replace("<pw>", value).replace("<token>", value).replace("§", "@")
        assert not any(value in one or one in value for one in _remembered(text)), text


@pytest.mark.parametrize(
    "line",
    [
        "Bed(password=tulips).water_all_of_them(with_it=Can)",
        "grow(password=bed.tulips,water(with_it=Can!2))",
        "password=tulips]+Beds[2!]",
    ],
)
def test_a_value_ends_before_the_code_that_follows_it(line: str) -> None:
    assert not _remembered(line) and not _remembered(f"`{line}`")


@pytest.mark.parametrize(
    ("line", "values"),
    [
        # Between quotes all of it is the value. Without them it is what stands before a comma.
        ('password: "Ab1!cd2)"', {"Ab1!cd2)"}),
        ('password: "P@ss{2026}"', {"P@ss" + "{2026}"}),
        ('password: "P@ss2026."', {"P@ss" + "2026."}),
        ('curl -u "kim:P§ss,w0rd!2026" a.co', {"P@ss" + ",w0rd!2026"}),
        ("password: K7tulip@Rq2x,user:admin", {"K7tulip@Rq2x"}),
        ("password: K7tulip@Rq2x;more", {"K7tulip@Rq2x"}),
        ("password: K7tulip@Rq2x|more", {"K7tulip@Rq2x"}),
        ("password: K7tulip@Rq2x!(staging)", set[str]()),
        ("password: 1Password,KeePass2", set[str]()),
        ("password: OAuth2Client,extra!", set[str]()),
        ("password: AuthV2Service;next!", set[str]()),
        ("password: 1Password,(manager)", set[str]()),
        ("password: Production!,next2", set[str]()),
        ("https://a.example:PORT?to=Kim_1§b.example", set[str]()),
        ("https://a.example:8080**,Kim_1§b.example", set[str]()),
        ("postgres://kim:pre_${DB_PASS}§db.example/x", set[str]()),
        ("postgres://kim:[DB_PASS_1]§db.example/x", set[str]()),
    ],
)
def test_where_a_value_ends_is_certain_or_nothing_is_remembered(
    line: str, values: set[str]
) -> None:
    assert _remembered(line.replace("§", "@")) == values


def test_a_password_that_a_computer_suggests_is_remembered() -> None:
    """Apple's have three groups of six, one capital and one digit. Some groups read like words."""
    r = random.Random(42)
    for _ in range(200):
        letters = r.choices(string.ascii_lowercase, k=18)
        capital, digit = r.sample(range(18), 2)
        letters[capital] = letters[capital].upper()
        letters[digit] = r.choice(string.digits)
        value = "-".join("".join(letters[n : n + 6]) for n in (0, 6, 12))
        assert _remembered(f"password: {value}") == {value}
    # As many words with more capitals are a name.
    assert not _remembered("password: " + "Garden-Tulips-Bench7")


def test_a_real_value_is_no_name() -> None:
    r = random.Random(5)
    for letters, size in ((string.ascii_letters + string.digits, 24), (_ALPHABET, 40)):
        said = ["".join(r.choices(letters, k=size)) for _ in range(500)]
        kept = sum(_remembered(f"api_key = {value}") == {value} for value in said)
        assert kept > 480, size
    for value in ("Garden" + "2026!", "Kim@" + "2026", "tulip-Bed_7#", "Rq2xK7tulip"):
        assert _remembered(f"password: {value}") == {value}


def test_nothing_teaches_that_is_not_hidden() -> None:
    for lines, _ in _DECIDED.values():
        for text in map(_filled, lines):
            value = _TOKEN if _TOKEN in text else VALUE
            start = text.index(value)
            end = start + len(value)
            # All of it, all but its last character, and nothing.
            for place in ([(0, end)], [(0, end - 1)], [(start + 1, end)], []):
                hidden = [(*one, "password") for one in place]
                said = {v for _, v in credential_text.taught(text, hidden)}
                assert said == ({value} if place == [(0, end)] else set()), text


def _changed(module: object, tmp_path: Path) -> str:
    """The version of ``module`` with one more line in its file."""
    source = Path(str(getattr(module, "__file__")))
    copy = tmp_path / source.name
    copy.write_text(source.read_text() + "\n# one more line\n")
    spec = importlib.util.spec_from_file_location("changed_" + source.stem, copy)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = loaded
    try:
        spec.loader.exec_module(loaded)
    finally:
        del sys.modules[spec.name]
    return str(loaded.VERSION)


def test_a_text_names_the_rule_it_was_written_under(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _changed(credential_text, tmp_path) != credential_text.VERSION
    before = _changed(credential_text, tmp_path)
    monkeypatch.setattr(builtins, "BUILTIN_DIGEST", "other leak rules")
    assert _changed(credential_text, tmp_path) != before
    before = _changed(history_known, tmp_path)
    assert before != history_known.VERSION
    monkeypatch.setattr(credential_text, "VERSION", "another rule")
    assert _changed(history_known, tmp_path) != before
