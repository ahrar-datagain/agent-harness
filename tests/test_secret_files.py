"""Which files are known by their name to hold secrets. A wrong yes leaves work behind, a wrong no lets a secret go."""

import base64
import html
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest

from harness_cli import main
from harness_core import creds, masked, paths, secret_files
from harness_core.leak import builtins

HOLDS = """
.env .ENV .env.local .env.production.local .env-staging .envrc prod.env prod.env.local prod.env.sh
a.pem a.key a.p8 a.p12 a.pfx a.ppk a.jks a.keystore a.kdbx a.gpg a.ovpn pins.undo
id_rsa id_dsa id_ecdsa id_ecdsa_sk id_ed25519 id_ed25519_sk
.netrc _netrc .pgpass .my.cnf .npmrc .pypirc .htpasswd .dockercfg .git-credentials .vault-token
credentials credentials.json .credentials.json .claude.json auth.json oauth_creds.json
service_account.json gcp-service-account.json service-account-prod.json client_secret.json client_secret_1-a.apps.json
kubeconfig kubeconfig.yaml prod.kubeconfig secret.yaml secrets.yml secrets.prod.yaml secrets.toml
terraform.tfstate terraform.tfstate.1700000000.backup prod.tfvars
serviceAccountKey.json serviceAccountKey-prod.json shop-firebase-adminsdk-x1y2z-0a1b2c3d4e.json firebase-adminsdk-x-1.json
application_default_credentials.json credentials.tfrc.json .terraformrc terraform.rc .dev.vars local.settings.json
key.properties keystore.properties .s3cfg .boto wp-config.php private.asc htpasswd .secrets token.json sa-key.json gcp-key.json
.env.test .env.ci id_rsa~.bak wp-config.php~ a.pem.~1~
.env.backup backend.env.backup .env~ .env.bak.2 id_rsa.bak a.pem.old .netrc.orig kubeconfig.save
.env.example.local .env.example.bak .env.example~
prod.envrc .flaskenv env env.production oauth_client_secret.json secret passwd creds passwords
cred.txt dev_credentials.txt secrets.csv passwords.txt password.txt postgres_password.txt db-password.txt
.vault_pass vault-password.txt .vault-password userlist.txt wg0.conf rclone.conf
passwords.json creds.json api_credentials.json app-secrets.yaml my.passwords.toml credentials.prod.yml secrets.conf
auth_tokens.json oauth_tokens.yaml api_token.json access-tokens.json shop.refresh_token.txt idTokens.toml sessionToken.json
cookies.txt shop.example_cookies.txt cookies.json storageState.json admin.storage-state.json a.har .bash_history .psql_history
"""
SHOWN = """
.env.defaults .dev.vars.example local.settings.example.json wp-config-sample.php
release.asc KEYS.asc gradle.properties serviceAccountKeys.md tokens.json token.js local.settings.md .secretsrc
.env.example .env.sample .env.template .env.dist .env-example .env.local.example .envrc.example prod.env.sample
credentials.json.example secrets.example.yml prod.tfvars.example service-account-example.json
id_rsa.pub id_ed25519_sk.pub a.crt
secrets-plan.md .env-moved-to-the-vault.txt secrets.md kubeconfig-howto.md credentials.md client_secret.md service_account.py prod.env.md
dev_credentials.txt.example secrets.example.txt forgot_password.txt reset-password.txt password_reset.txt no-secrets-here.txt
cookies.md cookies.ts en.cookies.json state.json stats_history.csv history.json app.conf wg.md env.md env.example environment
passwords.example.json creds.json.sample secrets.example.conf token_refresh.json passwords.ts password.json
valid_tokens.json design.tokens.json auth_tokens.example.json auth_tokens.py author_tokens.md
prod.env.js vite.env.d.ts env.py environment.yml credentials.py auth.py auth-en.json auth.en.json secrets.py secrets.prod.ts key.py keys.md monkey package.json tokens.css
"""


@pytest.mark.parametrize("name", HOLDS.split())
def test_a_name_that_says_so(name: str) -> None:
    assert secret_files.by_name(name)


@pytest.mark.parametrize("name", SHOWN.split())
def test_templates_public_keys_and_texts_about_secrets_are_shown(name: str) -> None:
    assert not secret_files.by_name(name)


@pytest.mark.parametrize(
    "name", ["id_rsa\n", "\n.env", "a\nb.pem", "id_rsa ", "a\n.env.local"]
)
def test_a_line_break_hides_no_name(name: str) -> None:
    assert secret_files.by_name(name)
    assert secret_files.by_path(f"sub\n/{name}")


PLACES = """
.kube/config .aws/config home/me/.AWS/credentials .docker/config.json app/.docker/config.json .gnupg/pubring.kbx
.ssh/config .codex/config.toml sub/id_rsa /home/me/.kube/cache/a.json
"""


@pytest.mark.parametrize("path", PLACES.split())
def test_a_folder_that_says_so(path: str) -> None:
    assert secret_files.by_path(path)
    assert secret_files.by_path(f"{path}\n")


@pytest.mark.parametrize(
    "path",
    "config app/config.json docker/config.json .docker/a.yml kube/config aws/config id_rsa/a.py".split(),
)
def test_other_folders_say_nothing(path: str) -> None:
    assert not secret_files.by_path(path)


def test_a_very_long_name_takes_no_longer_than_it_has_to() -> None:
    began = time.process_time()
    for name in (
        ".1" * 100_000 + "x",
        "~" * 200_000 + "x",
        "id_rsa" + ".bak~" * 50_000,
    ):
        secret_files.by_name(name)
    assert time.process_time() - began < 1


def test_what_the_leak_scan_takes_for_an_example_is_one_here_too() -> None:
    for name in builtins._PRODUCT_EXAMPLES:  # pyright: ignore[reportPrivateUsage]
        assert not secret_files.by_name(name), name


def test_a_file_that_the_leak_scan_knows_by_its_name_alone_is_known_here() -> None:
    """Its other names count only in one place, or mean something else than a secret."""
    for name in builtins._CREDENTIAL_NAMES:  # pyright: ignore[reportPrivateUsage]
        assert secret_files.by_name(name), name


# ---- What a command prints ---------------------------------------------------------------------------------------------

VALUE = "Invented+Pass/77 é!"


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


def test_a_part_that_waits_too_long_goes_as_a_note_and_the_rest_is_still_known() -> None:  # fmt: skip
    token = "".join(f"Tok{n:02}en-" for n in range(8))
    mask = masked.Mask([token])
    assert mask.feed(b"see:\n" + token[:30].encode() + b"\n") == b"see:\n"
    assert mask.line_waits and mask.line() == masked.NOTE + b"\n"
    assert not mask.line_waits and mask.line() == b""
    assert mask.feed(token[30:].encode() + b"\nend\n") == masked.NOTE + b"\nend\n"
    # In narrow lines the first one is too short to know it by. The others are not.
    out = b""
    for at in range(0, 64, 10):
        out += mask.feed(token[at : at + 10].encode() + b"\n") + mask.line()
    assert out.startswith(token[:10].encode() + b"\n" + masked.NOTE)
    assert token[10:18].encode() not in out and token[-8:].encode() not in out
    # What only looked like it goes on as it is.
    assert mask.feed(token[:30].encode() + b"\n") + mask.line() == masked.NOTE + b"\n"
    assert mask.feed(b"something else\n") == b"something else\n"
    assert mask.feed(token[:9].encode() + b"\n") + mask.line() == token[:9].encode() + b"\n"  # fmt: skip
    assert mask.feed(b"something else\n") == b"something else\n"
    # And where the stream ends in the middle of it.
    assert mask.feed(b"x " + token[:30].encode()) + mask.end() == b"x " + masked.NOTE


def test_a_whole_answer_of_a_site_is_cleaned() -> None:
    value = 'a<b&"c"-Invented'
    page = f"<p>{html.escape(value)}</p> you typed {value}, {json.dumps(value)}"
    said = masked.clean(page, [value])
    assert said.count("[vault value removed]") == 3 and "Invented" not in said
    assert masked.clean("nothing of it", [value]) == "nothing of it"


def _by_number(value: str, signs: str, shape: str) -> str:
    return "".join(shape.format(ord(one)) if one in signs else one for one in value)


def _in_pages(value: str) -> list[str]:
    """What web pages, programs and shells make of it, each written out by hand here."""
    percent = "".join(f"%{b:02X}" if chr(b) in "+/\"<>& '`=;" or b > 127 else chr(b) for b in value.encode())  # fmt: skip
    script = percent.replace("%27", "'")
    return [
        script,
        script.replace("%20", "+"),
        percent,
        percent.lower()
        if value == value.lower()
        else re.sub("%..", lambda m: m[0].lower(), percent),  # fmt: skip
        json.dumps(value).replace("/", "\\/"),
        json.dumps(json.dumps(value)),
        # A script with single quotes, which writes only those as a number.
        _by_number(value.replace("\\", "\\\\"), "'", "\\x{:02x}"),
        json.dumps(value)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e"),  # fmt: skip
        html.escape(value).replace("&#x27;", "&#39;"),
        html.escape(value).replace("&#x27;", "&#039;").replace("&quot;", "&#34;"),
        html.escape(value).replace("&#x27;", "&apos;"),
        *(
            _by_number(value, signs, shape)
            for signs in ("&<>\"'", "&<>\"'/", "&<>\"'+")
            for shape in ("&#{};", "&#x{:x};", "&#x{:X};")
        ),
        html.escape(value)
        .replace("&quot;", "&#x22;")
        .replace("/", "&#x2F;")
        .replace("`", "&#x60;")
        .replace("=", "&#x3D;"),
        html.escape(value)
        .replace("&quot;", "&#34;")
        .replace("&#x27;", "&#39;")
        .replace("+", "&#43;"),
        json.dumps(value)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("'", "\\u0027"),
        '"' + _by_number(value, "&<>\"'", "\\u{:04X}") + '"',
        '"' + _by_number(value, "&<>\"'+`", "\\u{:04X}") + '"',
        '"' + _by_number(value, "\\&<>\"'=;`-", "\\u{:04X}") + '"',
        repr(value),
        repr(value.encode()),
        shlex.quote(value),
        value.replace("'", "'\\''"),
        value.replace("'", "''"),
        *(
            _by_number(value, "&<>\"'", shape)
            for shape in ("&#X{:X};", "&#x{:04x};", "&#x{:04X};")
        ),
        html.escape(html.escape(value)),
        html.escape(html.escape(value).replace("&#x27;", "&#39;")),
        *(
            _by_number(value, signs, shape)
            for signs in ("'", "/", "'\"/")
            for shape in ("\\x{:02x}", "\\x{:02X}", "\\u{:04x}")
            if '"' not in value and "\\" not in value and value.isascii()
        ),
    ]


@pytest.mark.parametrize("value", [VALUE, "Inv'Pass\"<>&99", "inv(ented)*~'x y/z", "p@5s", "Inv'a+b=c`d;<e>-f/g&\"h"])  # fmt: skip
def test_what_a_page_or_a_program_makes_of_it_is_masked(value: str) -> None:
    for text in _in_pages(value):
        said = masked.clean(f"before {text} after", [value])
        assert "[vault value removed]" in said, text
        assert re.fullmatch(r"before \W*(b\W)?\[vault value removed\]\W* after", said), text  # fmt: skip


def test_a_short_value_and_a_broken_line_are_masked_in_base64() -> None:
    for n in range(3):
        value = "Inv" + "?" * 6 + ">" * 6
        wide = base64.b64encode(b"u" * n + b":" + value.encode()).decode()
        assert "+" in wide and "/" in wide
        for text in (wide, wide.replace("+", "-").replace("/", "_"), quote(wide, safe=""), quote(wide, safe="").replace("%2B", "%2b").replace("%2F", "%2f")):  # fmt: skip
            assert len(masked.clean(text, [value]).replace("[vault value removed]", "")) <= 12, text  # fmt: skip
    # Twice, as a store does it with what is one already, and as Windows writes a command.
    for value in ("Invented+Pass/77 é!", "p@5s"):
        for inner in (base64.b64encode(value.encode()), value.encode("utf-16-le")):
            for before in (b"", b"x", b"xy"):
                text = base64.b64encode(before + inner).decode()
                left = masked.clean(text, [value])
                assert len(left.replace("[vault value removed]", "")) <= 8, text
    basic = base64.b64encode(b"u:p@5s").decode()
    assert basic[3:7] not in masked.clean(f"Basic {basic}", ["p@5s"])
    token = "".join(f"Tok{n:02}en-" for n in range(12))
    wide = base64.encodebytes(token.encode()).decode()
    assert wide.count("\n") == 2
    for text in (
        wide,
        wide.replace("\n", "\r\n  "),
        "\n".join([token[:50], token[50:]]),
    ):
        mask = masked.Mask([token])
        pieces = [mask.feed(text[n : n + 7].encode()) for n in range(0, len(text), 7)]
        said = b"".join([*pieces, mask.end()]).decode()
        assert said.strip() in ("[vault value removed]", "[vault value removed]=")
    # A line that could go on in the next one waits for it a moment, and not for ever.
    mask = masked.Mask([token])
    assert mask.feed(b"ready T\n") == b"ready " and mask.line_waits
    assert mask.line() == b"T\n" and not mask.line_waits
    assert mask.feed(b"ready T") == b"ready " and not mask.line_waits
    # The ordinary text around it keeps its lines.
    text = f"one\n  two\n{token[:50]}\n{token[50:]}\nthree\n"
    assert masked.clean(text, [token]) == "one\n  two\n[vault value removed]\nthree\n"


def test_a_long_output_is_read_as_fast_as_it_comes() -> None:
    body = "\n".join(base64.b64encode(os.urandom(48)).decode() for _ in range(40))
    edge = "-----{} OPENSSH " + "PRIVATE KEY-----"
    key = f"{edge.format('BEGIN')}\n{body}\n{edge.format('END')}\n"
    mask, line = masked.Mask([key]), b"an ordinary line of a program that builds something\n"  # fmt: skip
    data = line * (1 << 16 // len(line))
    before = time.monotonic()
    for _ in range(16):
        mask.feed((line * 1300)[: 1 << 16])
    assert time.monotonic() - before < 8, len(data)
    # Something that repeats itself is let go at some time.
    mask = masked.Mask(["aaaa"])
    out = b"".join(mask.feed(b"a" * 60_000) for _ in range(6))
    assert masked.NOTE in out and b"aaaa" not in out + mask.end()


def test_a_key_of_many_lines_is_masked_line_by_line() -> None:
    key = "-----BEGIN X-----\n" + "\n".join("AbC9" * 12 for _ in range(3)) + "\n-----END X-----\n"  # fmt: skip
    mask = masked.Mask([key])
    said = mask.feed(b"  | " + b"AbC9" * 12 + b"\n") + mask.end()
    assert b"AbC9" not in said


def test_creds_exec_takes_its_options_before_and_behind_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    conf, value, show = (
        paths.resolve(),
        "Invented+Pass/77 é!",
        "import os, sys; v = os.environ['X']; ",
    )
    creds.put(conf, "old-key", scope="s", label="l", secret_bytes=value.encode(), backend="openssl-sealed")  # fmt: skip
    code = show + "print(base64.b64encode(v.encode()).decode())"
    assert main(["creds", "exec", "old-key", "--env", "X", "--", sys.executable, "-c", "import base64; " + code]) == 0  # fmt: skip
    said = capfd.readouterr().out
    assert "[vault value removed]" in said
    assert base64.b64encode(value.encode()).decode() not in said
    show += "print(len(v), sys.argv[1:])"
    python = [sys.executable, "-c", show]
    for typed, seen in (
        (["--env", "X", "old-key", *python, "-n", "--", "f"], "['-n', '--', 'f']"),
        (["--env", "X", "old-key", "--", *python, "a"], "['a']"),
    ):
        assert main(["creds", "exec", *typed]) == 0
        assert capfd.readouterr().out == f"{len(value)} {seen}\n"
