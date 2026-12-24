"""G.1 built-in classes: each red on a value planted at test time, each green on placeholders, documentation
addresses and example domains; the two profiles; the noreply allow set; window widths.

No literal in this file matches a pattern: every red value is built by concatenation at run time.
"""

import base64
import importlib
import json
import random
import re
import secrets
import string
from typing import Any
from urllib.parse import quote

import pytest

from harness_core.leak import (
    ALL_CLASSES,
    NOREPLY_ROLE_ADDRESSES,
    PRODUCT,
    PROFILES,
    STRICT,
    Ruleset,
    scan_text,
)
from harness_core.leak.builtins import VALUE_RULES
from harness_core.leak.text import MAX_BUILTIN_WIDTH, OVERLAP_BYTES

R = random.Random(secrets.randbits(64))
ALNUM = string.ascii_letters + string.digits
H = "/" + "home"
U = "/" + "Users"


def rnd(n: int, alphabet: str = ALNUM) -> str:
    return "".join(R.choice(alphabet) for _ in range(n))


def word(n: int = 10) -> str:
    return rnd(n, string.ascii_lowercase)


def mixed(n: int) -> str:
    """Random alphanumerics with at least one digit, one lower and one upper letter."""
    return (
        rnd(n - 3)
        + R.choice(string.digits)
        + R.choice(string.ascii_lowercase)
        + R.choice(string.ascii_uppercase)
    )


def hexgroup(n: int = 4) -> str:
    return rnd(n, "0123456789abcdef")


def octet() -> int:
    return R.randint(1, 254)


def public_ip() -> str:
    return f"{R.choice([34, 52, 81, 145])}.{octet()}.{octet()}.{octet()}"


def red_values() -> list[tuple[str, str]]:
    """(class, planted value) for every value class."""
    return [
        ("token.prefixed", word(4) + "_live_" + mixed(24)),
        ("token.prefixed", word(3) + "_sess_" + mixed(30)),
        ("token.prefixed", word(3) + "_test" + mixed(20)),
        ("token.anthropic", "s" + "k-ant-api03-" + rnd(60, ALNUM + "-_")),
        ("token.openai", "s" + "k-proj-" + rnd(40)),
        ("token.openai", "s" + "k-" + rnd(48)),
        ("token.github", "gh" + "p_" + rnd(36)),
        ("token.github", "github" + "_pat_" + rnd(60)),
        (
            "token.aws",
            "AK" + "IA" + rnd(15, string.ascii_uppercase + string.digits) + "Q",
        ),
        ("token.slack", "xo" + "xb-" + rnd(24)),
        ("token.stripe", "s" + "k_live_" + rnd(24)),
        ("token.google", "AI" + "za" + rnd(35)),
        ("token.brave", "BS" + "A" + mixed(27)),
        ("token.pem", "-----BEGIN " + "OPENSSH PRIVATE" + " KEY-----"),
        ("token.generic", f'api_key = "{mixed(32)}"'),
        ("token.generic", "PASSWORD=" + mixed(24)),
        ("token.dsn", "postgres" + "://app:" + mixed(18) + "@db.internal/x"),
        ("addr.ipv4_private", f"10.{octet()}.{octet()}.{octet()}"),
        ("addr.ipv4_private", f"192.168.{octet()}.{octet()}"),
        ("addr.ipv4_private", f"172.{R.randint(16, 31)}.{octet()}.{octet()}"),
        ("addr.ipv4_tailnet", f"100.{R.randint(64, 127)}.{octet()}.{octet()}"),
        ("addr.ipv6_private", "fd" + f"7a:115c:a1e0::{hexgroup()}"),
        (
            "addr.ipv6_private",
            "fd" + ":".join([hexgroup(2)] + [hexgroup(4) for _ in range(7)]),
        ),
        ("addr.ipv6_private", "fc" + f"00::{hexgroup()}:{hexgroup()}"),
        ("addr.ipv6_private", "fe" + f"80::{hexgroup()}%eth0"),
        (
            "addr.ipv6_private",
            "FE" + "80:0000:0000:0000:0202:B3FF:FE1E:" + hexgroup(4).upper(),
        ),
        ("addr.ipv6_private", "::" + f"ffff:10.{octet()}.{octet()}.{octet()}"),
        ("addr.ipv6_private", "::" + "ffff:c0a8:" + hexgroup(4)),
        (
            "addr.ipv6_private",
            "0:0:0:0:0:" + f"ffff:172.{R.randint(16, 31)}.{octet()}.{octet()}",
        ),
        (
            "addr.tailnet_host",
            f"{word(6)}.tail{rnd(6, string.ascii_lowercase + string.digits)}.ts.net",
        ),
        ("path.home", f"{H}/{word(7)}/project"),
        ("path.home", f"{U}/{word(7)}/Library"),
        ("path.home", "C:" + "\\" + "Users" + "\\" + word(7) + "\\AppData"),
        ("path.uid_runtime", "/run/user/" + str(R.randint(1000, 60000)) + "/bus"),
        ("person.email", f"{word(6)}.{word(5)}@{word(8)}.io"),
        ("ref.t3", "t3-" + "thread://v2/" + rnd(8, "0123456789abcdef")),
        ("ref.t3", "thread:" + "delegated-task:" + word(8)),
        ("ref.t3", "mcp:" + "launch:" + rnd(8, "0123456789abcdef")),
    ]


def found(rs: Ruleset, text: str) -> set[tuple[int, int, str]]:
    return {(h.line, h.col, h.pattern_id) for h in scan_text(rs, text, path="t").hits}


@pytest.mark.parametrize("case", range(len(red_values())))
def test_each_class_red_at_its_line_and_column(case: int) -> None:
    cls, value = red_values()[case]
    pad = " " * R.randint(0, 9)
    text = f"first line\n{pad}x = {value} ;\nlast\n"
    col = len(pad) + len("x = ") + 1
    hits = found(Ruleset.local(), text)
    assert (2, col, cls) in hits, (
        f"{cls} missed"
    )  # the message names the class, never the value


def test_an_interface_address_with_its_prefix_is_still_a_host() -> None:
    rs = Ruleset.local()
    v4 = f"192.168.{octet()}.{R.randint(1, 254)}/24"
    v6 = "fd" + f"12::{R.randint(1, 9)}/64"
    assert {p for _, _, p in found(rs, f"addr {v4}\n")} == {"addr.ipv4_private"}
    assert {p for _, _, p in found(rs, f"addr {v6}\n")} == {"addr.ipv6_private"}


def test_ipv4_target_only_in_address_positions() -> None:
    ip = public_ip()
    rs = Ruleset.local()
    assert "addr.ipv4_target" in {p for _, _, p in found(rs, f"ssh admin@{ip}\n")}
    assert "addr.ipv4_target" in {
        p for _, _, p in found(rs, f"curl http://{ip}:8080/\n")
    }
    assert "addr.ipv4_target" in {p for _, _, p in found(rs, f"ssh -p 22 {ip}\n")}
    assert found(rs, f"resolver {ip} and dns\n") == set()


GREEN = [
    # Keep the sample random without changing the case ID on each collection.
    pytest.param(word(4) + "_live_<token>", id="generated-live-placeholder"),
    "check_live_reload_works_2024 and is_test_case_for_the_parser_v2",
    "unit_test_ab12cd unit_test_ab12cd34ef56gh unit_test_ParseJsonBody2Quickly",
    "s" + "k-ant-<your key>",
    "ri" + "s" + "k-assessment-framework-for-everyone-in-the-company-today",
    "gh" + "p_<token>",
    "AK" + "IA" + "IOSFODNN7" + "EXAMPLE",
    "token = get_token()",
    'password = os.environ["APP_PASSWORD_2"]',
    'api_key: "<your-api-key>"',
    "secret = settings.SECRET_KEY_VALUE_2",
    '"token": "abcdefghijklmnopqrstuvwxyz"',
    "postgres" + "://<user>:<password>@db/x",
    "postgres" + "://${DB_USER}:${DB_PASSWORD}@db/x",
    "postgres" + "://db.internal/app",
    "192.0.2.10 198.51.100.7 203.0.113.5 127.0.0.1 0.0.0.0 255.255.255.255",
    "v10.1.2.3 and version 10.1.2.3 and Version: 192.168.1.1 and version=100.64.1.1",
    "1.2.3.4.5 is a long dotted number",
    "2001:db8::1 2001:0db8:0000:0000:0000:0000:0000:0001 ::1 [::1]:8080 ::ffff:8.8.8.8",
    "std::vector fd12: fe:80:00:11:22:33 feed::1 0xfd00:1 a:b:c deadbeeffd12::1",
    "networks: 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 fc00::/7 fe80::/10 fd00::/8",
    "<tailnet-host> and *.ts.net",
    f"{H}/<user>/x {H}/example/x {H}/runner/work {H}/linuxbrew/.linuxbrew {U}/Shared/x",
    f"$HOME/x ~/x {H}/$USER/x {H}/${{USER}}/x https://example.com{H}/someone",
    "/run/user/$UID/bus /run/user/<uid>/bus",
    "a@example.com x@sub.example.org 12345+bot@users.noreply.github.com user@host.test",
    "Co-Authored-By: Claude <noreply@anthropic.com> and noreply@github.com",
    "git@github.com:acme/example.git and icon@2x.png",
    "t3-" + "thread://v2/<thread>",
]


@pytest.mark.parametrize("text", GREEN)
def test_green_placeholders_documentation_values_and_versions(text: str) -> None:
    assert found(Ruleset.local(), text + "\n") == set()


def test_noreply_role_addresses_are_exactly_the_ruled_set() -> None:
    assert NOREPLY_ROLE_ADDRESSES == {"noreply@anthropic.com", "noreply@github.com"}
    other = "no" + "reply@" + word(8) + ".com"
    assert any(p == "person.email" for _, _, p in found(Ruleset.local(), other))


def test_profiles_are_the_documented_sets() -> None:
    assert STRICT == ALL_CLASSES
    assert PROFILES == {"strict": STRICT, "product": PRODUCT}
    expected_product = {
        "token.prefixed",
        "token.anthropic",
        "token.openai",
        "token.github",
        "token.aws",
        "token.slack",
        "token.stripe",
        "token.google",
        "token.brave",
        "token.pem",
        "token.generic",
        "token.jwt",
        "token.dsn",
        "path.home",
        "path.uid_runtime",
        "addr.ipv4_tailnet",
        "addr.tailnet_host",
        "ref.t3",
        "file.env",
        "file.credential_location",
        "file.local_state",
        "file.db_dump",
        "binary.not_allowed",
        "binary.store",
        "denylist",
    }
    assert set(PRODUCT) == expected_product
    assert STRICT - PRODUCT == {
        "addr.ipv6_private",
        "person.email",
        "addr.ipv4_private",
        "addr.ipv4_target",
        "file.generic_name",
        "file.browser_profile",
        "file.export",
    }


def test_product_profile_skips_ordinary_product_content() -> None:
    rs = Ruleset.local(classes=PRODUCT)
    text = (
        f"support: {word(6)}@{word(8)}.io\n"
        f"db: 10.{octet()}.{octet()}.{octet()}\n"
        f"ssh deploy@{public_ip()}\n"
    )
    assert found(rs, text) == set()
    assert rs.path_hits("config/settings.toml") == []
    assert rs.path_hits("locales/en/auth.json") == []
    secret = "gh" + "p_" + rnd(36)
    assert "token.github" in {p for _, _, p in found(rs, f"x {secret}\n")}
    assert not found(rs, f"{H}/{word(6)}/x\n")


def test_unknown_class_refused() -> None:
    from harness_core.leak import LeakError

    with pytest.raises(LeakError) as err:
        Ruleset.local(classes=frozenset({"token.github", "token." + word(5)}))
    assert err.value.code == "leak_unknown_class"


PATH_CASES = [
    ("file.env", ".env", True),
    ("file.env", "deploy/.env.production", True),
    ("file.env", "service/service.env", True),
    ("file.env", ".env.example", False),
    ("file.env", ".env.sample", False),
    ("file.credential_location", "x/.codex/auth.json", True),
    ("file.credential_location", "x/.claude/.credentials.json", True),
    ("file.credential_location", "x/.ssh/id_ed25519", True),
    ("file.credential_location", "x/.t3/userdata/secrets/a", True),
    ("file.credential_location", "x/.claude.json", True),
    ("file.credential_location", "docs/ssh.md", False),
    ("file.generic_name", "locales/en/auth.json", True),
    ("file.generic_name", "auth-prod.json", True),
    ("file.generic_name", "authors.json", False),
    ("file.generic_name", "settings.toml", True),
    ("file.generic_name", "settings.example.toml", False),
    ("file.generic_name", "lane/compact/x.md", True),
    ("file.generic_name", "Caddyfile", True),
    ("file.browser_profile", "chrome/profile/Cookies", True),
    ("file.local_state", "data/app.sqlite", True),
    ("file.local_state", "data/app.db-wal", True),
    ("file.local_state", "docs/state.md", False),
    ("file.db_dump", "db-dumps/x.sql", True),
    ("file.db_dump", "backup.dump", True),
    ("file.export", "lanes/l1/exports/a.txt", True),
    ("file.export", "lanes/exports.md", False),
]


@pytest.mark.parametrize(("cls", "path", "hit"), PATH_CASES)
def test_path_classes(cls: str, path: str, hit: bool) -> None:
    assert (cls in Ruleset.local().path_hits(path)) is hit


def _max_width(rx: re.Pattern[str]) -> int:
    """The regex engine's own width analysis (test-only use of its private parser)."""
    parse: Any = getattr(importlib.import_module("re._parser"), "parse")
    width: tuple[int, int] = parse(rx.pattern, rx.flags).getwidth()
    return width[1]


def test_every_builtin_span_regex_is_bounded_below_the_window_overlap() -> None:
    assert MAX_BUILTIN_WIDTH < OVERLAP_BYTES
    for rule in VALUE_RULES:
        for rx in rule.regexes:
            assert _max_width(rx) <= MAX_BUILTIN_WIDTH, rule.classes


def additional_forms() -> list[tuple[str, str, int]]:
    name = word()
    value = mixed(24)
    punctuated = value[:8] + "!@" + value[8:]
    host = "@localhost"
    v6 = "fd" + f"7a:115c:a1e0::{hexgroup()}"
    prefix = "zz" + "_live_"
    digits = "0123456789abcdef"
    return [
        ("addr.ipv4_tailnet", f"100.64.{octet()}.{octet()}/32", 1),
        ("addr.ipv4_private", f"192.168.{octet()}.{octet()}/32", 1),
        ("addr.ipv6_private", v6 + "/128", 1),
        ("addr.ipv6_private", "host:" + v6, 6),
        ("addr.ipv6_private", "node:" + v6, 6),
        ("path.home", f"file://{U}/{name}/x", 8),
        ("path.home", f"file://{H}/{name}/x", 8),
        ("path.uid_runtime", "file://" + "/run/user/" + str(octet()) + "/bus", 8),
        ("path.home", f"{U.lower()}/{name}/x", 1),
        ("token.dsn", "postgresql+asyncpg://app:" + value + host, 1),
        ("token.dsn", "https://app:" + value + host, 1),
        ("token.dsn", "redis://:" + value + host, 1),
        ("token.dsn", "postgres://app:%21" + value + host, 1),
        ("token.dsn", "postgres://app:$" + "NAME-" + value + host, 1),
        ("token.generic", "Authorization: " + "Bearer " + value, 1),
        ("token.generic", f'PASSWORD="{punctuated}"', 1),
        ("token.generic", f"password='{punctuated}'", 1),
        ("token.prefixed", prefix + (digits.upper() * 2), 1),
        ("token.prefixed", prefix + digits + digits[:8], 1),
        ("token.prefixed", prefix + hexgroup(24), 1),
    ]


@pytest.mark.parametrize("case", range(len(additional_forms())))
def test_additional_forms_in_active_profiles(case: int) -> None:
    cls, value, col = additional_forms()[case]
    for classes in (STRICT, PRODUCT):
        hits = found(Ruleset.local(classes=classes), value)
        tolerated = classes == PRODUCT and cls in {
            "path.home",
            "token.dsn",
            "addr.ipv4_tailnet",
        }
        assert ((1, col, cls) in hits) == (cls in classes and not tolerated), cls


def test_slash_prefixed_values_require_evidence_of_a_path() -> None:
    # Each block starts with a slash even after base64 encoding the pair.
    block = bytes([252, *range(39, 50)])
    value = base64.b64encode(block * 2).decode()
    assert value.startswith("/") and value.count("/") == 2
    strict = Ruleset.local()
    product = Ruleset.local(classes=PRODUCT)
    for rs in (strict, product):
        for prefix in ("password=", "Bearer "):
            assert "token.generic" in {hit[2] for hit in found(rs, prefix + value)}
    for route in (
        "/invite/" + value[1:16],
        value[:16] + "/images",
        "/([A-Za-z0-9_-]+)",
    ):
        line = "token=" + repr(route)
        assert found(strict, line)
        assert not found(product, line)


def test_placeholder_and_address_boundaries() -> None:
    rs = Ruleset.local()
    for placeholder in ("%s", "<password>", "$" + "{DB_PASSWORD}"):
        assert not found(rs, "redis://:" + placeholder + "@localhost")
    assert not found(rs, "Authorization: " + "Bearer " + "$" + "{API_TOKEN}")
    assert not found(rs, "https://example.com" + U.lower() + "/" + word())
    assert not found(rs, "2001:db8:" + "fd" + "12::1")


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
@pytest.mark.parametrize("case", range(5))
def test_quoted_validation_messages(classes: frozenset[str], case: int) -> None:
    messages = (
        "password = " + '"Must be at least 12 characters long"',
        "token: " + '"See RFC 6749 section 4.1 for details"',
        "secret = " + '"Set via vault path /v1/app/config"',
        "api_key = " + '"Missing env var (exit code 42)"',
        json.dumps({"password": "Minimum length is 16 characters"}),
    )
    assert not found(Ruleset.local(classes=classes), messages[case])


def encoded(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
@pytest.mark.parametrize("case", range(6))
def test_standalone_credentials(classes: frozenset[str], case: int) -> None:
    header = json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":"))
    payload = encoded(json.dumps({"sub": word()}))
    signature = (
        base64.urlsafe_b64encode(b"\xfb\xff" + mixed(30).encode()).decode().rstrip("=")
    )
    tail = "." + payload + "." + signature
    basic = base64.b64encode(f"{word(4)}:{mixed(8)}".encode()).decode()
    forms = (
        ("token.jwt", encoded(header) + tail),
        ("token.jwt", encoded(" \n" + json.dumps({"alg": word()})) + tail),
        ("token.generic", "Bearer " + mixed(24)),
        ("token.generic", "bEaReR\t" + word(9) + "_" + mixed(16)),
        ("token.generic", "Basic " + basic),
        ("token.generic", "basic " + basic.rstrip("=")),
    )
    cls, value = forms[case]
    prefix = "upstream returned "
    assert found(Ruleset.local(classes=classes), prefix + value) == {
        (1, len(prefix) + 1, cls)
    }


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
def test_jwt_requires_top_level_alg(classes: frozenset[str]) -> None:
    rs = Ruleset.local(classes=classes)
    tail = "." + "foo" + "." + "bar"
    for header in ({}, {"typ": "JWT"}, {"nested": {"alg": word()}}, {"ALG": word()}):
        assert not found(rs, encoded(json.dumps(header)) + tail)
    assert found(rs, encoded(json.dumps({"alg": word()})) + tail) == {
        (1, 1, "token.jwt")
    }


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
def test_basic_boundary_at_first_equals(classes: frozenset[str]) -> None:
    rs = Ruleset.local(classes=classes)
    value = "user" + ":" + "p"
    for extra in ("", "p", "pp"):
        padded = "basic " + base64.b64encode((value + extra).encode()).decode()
        body = padded.rstrip("=")
        for text in (body + "=foo", body + "==foo", body, padded):
            assert rs.spans(text) == [(0, len(body), "token.generic")]
    assert not found(rs, "basic " + encoded(word(6)) + "=foo")
    assert not found(
        rs, "basic " + encoded(value) + "a=foo"
    )  # impossible base64 length


def test_rejected_scheme_does_not_consume_the_next_credential() -> None:
    rs = Ruleset.local()
    basic = base64.b64encode(f"{word()}:{mixed(16)}".encode()).decode()
    for credential in ("Bearer " + mixed(24), "Basic " + basic):
        assert found(rs, "Basic " + credential) == {(1, 7, "token.generic")}
        assert found(rs, "Authorization: " + credential) == {(1, 1, "token.generic")}


def test_credential_prose_and_base64_controls() -> None:
    rs = Ruleset.local()
    plain = encoded(word(48))
    header = encoded(json.dumps({"alg": word()}))
    tail = "." + plain + "." + plain
    for value in (
        "Bearer authentication",
        "Bearer responsibilities and basic implementation details",
        "Basic authentication is optional",
        "Basic " + plain,
        "Bearer " + "<token>",
        plain,
        plain + tail,
        encoded("[1, 2]") + tail,
        encoded("{invalid}") + tail,
        header + "." + plain,
        header + ".." + plain,
        header + "." + plain + ".",
    ):
        assert not found(rs, value)


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
@pytest.mark.parametrize("case", range(3))
def test_local_file_authority(classes: frozenset[str], case: int) -> None:
    rs = Ruleset.local(classes=classes)
    cls, path = (
        ("path.home", f"{H}/{word()}/x"),
        ("path.home", f"{U}/{word()}/x"),
        ("path.uid_runtime", "/run/user/" + str(octet()) + "/bus"),
    )[case]
    for prefix in ("file://localhost", "FILE://LocalHost"):
        expected: set[tuple[int, int, str]] = (
            set()
            if classes == PRODUCT and cls == "path.home"
            else {(1, len(prefix) + 1, cls)}
        )
        assert found(rs, prefix + path) == expected
    for prefix in (
        "https://localhost",
        "file://example.invalid",
        "profile://localhost",
    ):
        assert not found(rs, prefix + path)
    assert not found(rs, "file://localhost" + H + "/example/x")


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
def test_basic_readable_text(classes: frozenset[str]) -> None:
    rs = Ruleset.local(classes=classes)
    assert not found(rs, "pypdf - Basic Operations")
    for raw in (b":\xff\x00", b"example:\x00", b"ordinary text"):
        assert not found(rs, "Basic " + base64.b64encode(raw).decode())
    for name in ("", word(), "Δ"):
        data = base64.b64encode(f"{name}:{mixed(16)}".encode()).decode()
        assert found(rs, "Basic " + data) == {(1, 1, "token.generic")}


@pytest.mark.parametrize(
    "prefix,size,letter",
    [
        ("gh" + "p_", 36, "x"),
        ("github" + "_pat_", 52, "Z"),
        ("s" + "k-proj-", 39, "1"),
        ("s" + "k-", 50, "y"),
        ("s" + "k-ant-", 44, "a"),
        ("s" + "k-ant-api03-", 55, "0"),
        ("AK" + "IA", 16, "A"),
        ("xo" + "xb-", 20, "x"),
        ("s" + "k_live_", 32, "c"),
        ("r" + "k_live_", 24, "Z"),
        ("AI" + "za", 35, "b"),
        ("acme" + "_test_", 30, "0"),
    ],
)
def test_uniform_token_samples(prefix: str, size: int, letter: str) -> None:
    rs = Ruleset.local()
    sample = prefix + letter * size
    assert not found(rs, sample)
    assert found(rs, sample[:-1] + ("B" if letter != "B" else "C"))


@pytest.mark.parametrize(
    "name", ["you", "yourname", "your-name", "user", "username", "me", "name", "ubuntu"]
)
def test_documentation_homes(name: str) -> None:
    rs = Ruleset.local()
    for prefix, sep in (
        (H, "/"),
        (U, "/"),
        ("C:" + "\\Users", "\\"),
        ("C:" + "\\\\Users", "\\\\"),
    ):
        assert not found(rs, sep.join([prefix, name, "file"]))
        for sample in (name.upper(), name.title()):
            assert not found(rs, sep.join([prefix, sample, "file"]))
        for other in (name + "1", name.upper() + "1", word()):
            assert found(rs, sep.join([prefix, other, "file"])) == {(1, 1, "path.home")}


def test_exact_example_address_domain() -> None:
    rules = Ruleset.local()
    local = word() + "@"
    for other in ("sub.acme.com", "notacme.com", "acme.com.org"):
        assert any(p == "person.email" for _, _, p in found(rules, local + other))
    for example in ("acme.com", "ACME.COM"):
        assert not found(rules, local + example)


@pytest.mark.parametrize(
    ("prefix", "sep"), [("xo" + "xb-", "-"), ("github" + "_pat_", "_")]
)
def test_grouped_placeholder(prefix: str, sep: str) -> None:
    sample = prefix + sep.join(["x" * 4] * 10)
    assert not found(Ruleset.local(), sample)
    assert found(Ruleset.local(), sample[:-1] + "y")


@pytest.mark.parametrize("end", [b"\n", b"\r\n", b"\t ", b"\xe9", b"\xe9 \r\n"])
def test_basic_decoded_text(end: bytes) -> None:
    text = (
        ("Authorization: " if b"\xe9" in end else "")
        + "Basic "
        + base64.b64encode(word().encode() + b":" + word().encode() + end).decode()
    )
    for classes in (STRICT, PRODUCT):
        rs = Ruleset.local(classes=classes)
        assert found(rs, text) == {(1, 1, "token.generic")}
        for value in (b"text:\x00 \r\n", b"text:\tmore", b"text:\x92"):
            assert not found(rs, "Basic " + base64.b64encode(value).decode())


@pytest.mark.parametrize(
    "heading", ["Overview", "Output", "Ordering", "Override", "Outcome", "On-Call"]
)
def test_basic_heading(heading: str) -> None:
    for classes in (STRICT, PRODUCT):
        rs = Ruleset.local(classes=classes)
        for word_form in (heading, heading.lower(), heading.upper()):
            assert not found(rs, "## Basic " + word_form)


@pytest.mark.parametrize("header", [False, True])
@pytest.mark.parametrize(
    ("raw", "kind"),
    [
        ("admin:pässword".encode("latin-1"), "latin"),
        ("admin:pässword".encode(), "utf"),
        (b":token", "empty-user"),
        (b":", "empty"),
        (b"::: \r\n", "empty"),
        (b":x", "padded"),
        (b":x", "word"),
    ],
)
def test_basic_context(header: bool, raw: bytes, kind: str) -> None:
    token = base64.b64encode(raw).decode()
    if kind in ("padded", "word"):
        assert token.endswith("=") and token.rstrip("=").istitle()
    if kind == "word":
        token = token.rstrip("=")
    sample = ("Authorization: " if header else "") + "Basic " + token
    expected = kind != "empty" and (header or kind not in ("word", "latin"))
    for classes in (STRICT, PRODUCT):
        actual = found(Ruleset.local(classes=classes), sample)
        assert actual == ({(1, 1, "token.generic")} if expected else set())


def test_product_homes_follow_login_and_home_and_invalidate_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    login = word()
    directory = word()
    monkeypatch.setenv("LOGNAME", login)
    monkeypatch.setenv("HOME", H + "/" + directory)
    rules = Ruleset.local(classes=PRODUCT)
    for name in (login, directory):
        for root in (H, U):
            assert found(rules, f"{root}/{name}/project") == {(1, 1, "path.home")}
    monkeypatch.setenv("HOME", H + "/" + word())
    assert rules.hash != Ruleset.local(classes=PRODUCT).hash
    for classes in (STRICT, PRODUCT):
        assert not found(
            Ruleset.local(classes=classes), "GET " + U.lower() + "/42/settings"
        )


@pytest.mark.parametrize(
    ("text", "strict_stops", "product_stops"),
    [
        # What stands behind the host is no password, although an "@" comes after it. In strict an e-mail address stops
        # a push by itself. "§" is written for "@", so that this file holds no address.
        ("https" + "://user:${PASS}§example.com?email=alice§example.com", False, False),
        (
            "postgres"
            + "://user:password§localhost:5432?options=-c%20user=ops§corp.com",
            True,
            False,
        ),
        (
            "https" + "://user:${TOKEN}§registry.example.com:443?pkg=§myorg",
            False,
            False,
        ),
        ("postgres" + "://user:${DB_PASS}§db.example.com:5432#ref§1", False, False),
        ("postgres" + "://user:${PASS}§${HOST:-a§b}:5432/db", False, False),
        (
            "[db](https" + "://user:password§example.com)(mailto:alice§example.com)",
            False,
            False,
        ),
        ("|postgres" + "://user:password§localhost:5432|ops§corp.com|", True, False),
        (
            "URL=https" + "://user:pass§localhost:8080?x=1&to=alice§example.com",
            False,
            False,
        ),
        (
            "smtp"
            + "://user:${SMTP_PASS}§smtp.example.com:587?from=noreply§example.com",
            False,
            False,
        ),
        ("smtp" + "://admin:admin§localhost:1025", False, False),
        ("ftp" + "://anonymous:guest§ftp.example.org/pub", False, False),
        ("ftp" + "://anonymous:alice§example.com§mirror.example.org/pub", False, False),
        ("ftp" + "://anonymous:anonymous§ftp.example.org/pub", False, False),
        ("ldap" + "://cn=admin,dc=example,dc=com:secret§localhost:389", False, False),
        ("sftp" + "://deploy:${SFTP_PASS}§files.example.com/uploads", False, False),
        (
            "https" + "://user:${PASS}§example.com/?email=alice§example.com",
            False,
            False,
        ),
        ("https" + "://user:${PASS}§example.com/§scope/pkg", False, False),
        ("postgres" + "://app:P§ssw0rd!2026§db.prod.io:5432/prod", True, True),
        ("postgres" + "://app:P§ss§w0rd!2026§db.prod.io:5432/prod", True, True),
        ("postgres" + "://app:P§ss,w0rd!2026§db.prod.io:5432/prod", True, True),
        ("smtp" + "://alice§corp.com:Summer2026!x§smtp.corp.com:587", True, False),
    ],
)
def test_an_address_stops_a_push_only_for_its_password(
    text: str, strict_stops: bool, product_stops: bool
) -> None:
    """Whoever is stopped for nothing learns to go around the check. So what is widened for reading a text (the history's
    own rule) is not widened here."""
    text = text.replace("§", "@")
    for classes, stops in ((STRICT, strict_stops), (PRODUCT, product_stops)):
        hits = scan_text(Ruleset.local(classes=classes), text, path="doc.md").hits
        assert bool(hits) is stops, (text, hits)


def test_product_dsn_context_does_not_weaken_strict() -> None:
    secret = mixed(32)
    prefix = "postgresql://" + word() + ":" + secret + "@"
    strict = Ruleset.local()
    product = Ruleset.local(classes=PRODUCT)
    for host in (
        "localhost:5432",
        "127.0.0.1",
        "[::1]:5432",
        "db.example.net",
        "db.invalid",
        "acme.test",
        "acme.example",
    ):
        assert not found(product, prefix + host)
        assert any(p == "token.dsn" for _, _, p in found(strict, prefix + host))
    for host in ("db", "example.com.acme.io", "localhost.acme.io"):
        assert found(product, prefix + host) == {(1, 1, "token.dsn")}
    for value in ("{password}", "$" + "{x}", "%s", "<x>", "…", "***"):
        assert not found(product, "postgresql://" + "app:" + value + "@db")


@pytest.mark.parametrize(
    "label",
    [
        "api_key",
        "access-key-id",
        "privatekey",
        "password",
        "pwd",
        "passWd",
        "client_secret",
        "refreſh-token",
        "API_KEY",
        "paſſword",
        "auth_TOKEn",
        "Authorization: BeArEr",
    ],
)
def test_candidate_checks_keep_original_offsets(label: str) -> None:
    lead = "İ𐐀 "
    value = mixed(28)
    line = label + (" " if "BeArEr" in label else '"\t\t\t\t\t\t\t\t:= ') + value
    for end in ("", "\r\n"):
        assert found(Ruleset.local(), lead + line + end) == {
            (1, len(lead) + 1, "token.generic")
        }


def test_candidate_after_long_empty_prefix_across_read_boundary() -> None:
    from harness_core.leak.text import SEGMENT_BYTES

    prefix = " " * (SEGMENT_BYTES - 5)
    sample = prefix + "API_KEY = " + mixed(32) + "\n"
    assert found(Ruleset.local(classes=PRODUCT), sample) == {
        (1, len(prefix) + 1, "token.generic")
    }


@pytest.mark.parametrize("quote", ['"', "'"])
def test_product_escaped_bearer_parameter(quote: str) -> None:
    head = "WWW-Authenticate: Bearer " + "resource_metadata="
    sample = head + "\\" + quote + "https://example.com" + "\\" + quote
    assert found(Ruleset.local(), sample)
    product = Ruleset.local(classes=PRODUCT)
    assert not found(product, sample)
    assert found(product, head + "\\other")


@pytest.mark.parametrize("pair", ["user:pass", "guest:guest", "acme:acme", "app:pw"])
def test_product_basic_examples(pair: str) -> None:
    sample = "Authorization: Basic " + base64.b64encode(pair.encode()).decode()
    assert found(Ruleset.local(), sample)
    assert not found(Ruleset.local(classes=PRODUCT), sample)


@pytest.mark.parametrize(
    "name",
    [
        "test_token_value_1",
        "v2_alpha_beta_gamma_delta",
        "unit-test-version-12",
        "version.10.alpha.beta",
    ],
)
def test_product_version_labels(name: str) -> None:
    sample = 'auth_token = "' + name + '"'
    assert found(Ruleset.local(), sample)
    assert not found(Ruleset.local(classes=PRODUCT), sample)


def test_product_examples_still_stop_keys() -> None:
    product = Ruleset.local(classes=PRODUCT)
    for cls, value in red_values():
        if not cls.startswith("token.") or cls in ("token.dsn", "token.generic"):
            continue
        assert cls in {kind for _, _, kind in found(product, "token = " + value)}
        for raw in ("app:" + value, ":" + value, value + ":"):
            sample = "Authorization: Basic " + base64.b64encode(raw.encode()).decode()
            assert found(product, sample)
    for value in (
        mixed(32),
        "unit-test-version-123",
        "v123_alpha_beta_gamma",
        "test_token_12_34",
    ):
        assert found(product, 'token = "' + value + '"')


def test_mixed_prefixed_sample_with_repeated_characters() -> None:
    """A fixed draw of mixed(20) with 13 distinct characters, below 3.5 bits."""
    from harness_core import credential_text

    prefix = "tjp" + "_test"
    tail = "NMdyn1w3NNiL3iGb33fG"
    assert len(tail) == 20 and len(set(tail)) == 13
    value = prefix + tail
    product = Ruleset.local(classes=PRODUCT)
    for profile in (STRICT, PRODUCT):
        assert (1, 1, "token.prefixed") in found(Ruleset.local(classes=profile), value)
    for user, password in ((value, "x"), ("x", value), (value, value)):
        sample = f"https://{user}:{password}@localhost/"
        assert (1, 1, "token.dsn") in found(product, sample)
    assert any(
        hit.kind == "prefixed secret" and hit.sure
        for hit in credential_text.find(value)
    )
    for example in (
        "ParseJsonBody2Quickly",
        "<enter-your-value-here>",
        "X" * 20,
        "aB1x" * 5,
        "aB1x" * 4 + "x2Q",
        "aB1x" * 3 + "-" + "aB1x" * 2,
    ):
        assert not found(product, prefix + example)


@pytest.mark.parametrize("target", ["basic", "service", "localhost", "db.example.net"])
@pytest.mark.parametrize(
    "dummy", ["x", "password", "token", "none", "null", "postgres"]
)
def test_keys_in_either_field(target: str, dummy: str) -> None:
    product = Ruleset.local(classes=PRODUCT)
    keys = [
        (cls, key)
        for cls, key in red_values()
        if cls.startswith("token.") and cls not in {"token.dsn", "token.generic"}
    ]
    keys += [
        ("token.stripe", "r" + "k_live_" + mixed(24)),
        ("token.jwt", encoded('{"alg":"HS256"}') + ".payload.signature"),
        ("random", mixed(24)),
    ]
    failed: list[tuple[str, str]] = []
    for cls, value in keys:
        for location, user, password in (
            ("user", value, dummy),
            ("password", dummy, value),
            ("both", value, value),
        ):
            if target == "basic":
                pair = f"{user}:{password}".encode()
                text = "Authorization: Basic " + base64.b64encode(pair).decode()
                expected = "token.generic"
            else:
                text = (
                    "https://"
                    + f"{quote(user, safe='')}:{quote(password, safe='')}@{target}/"
                )
                expected = "token.dsn"
            stop = cls != "random" or target in ("basic", "service")
            if ((1, 1, expected) in found(product, text)) != stop:
                failed.append((cls, location))
    assert not failed


@pytest.mark.parametrize(
    ("user", "password"),
    [
        ("user", "pass"),
        ("admin", "admin"),
        ("postgres", "postgres"),
        ("app", "pw"),
        ("guest", "guest"),
        ("developer42@example.org", "x"),
        ("{user}", "{password}"),
    ],
)
def test_ordinary_pairs_still_pass(user: str, password: str) -> None:
    product = Ruleset.local(classes=PRODUCT)
    pair = f"{user}:{password}".encode()
    assert not found(product, "Authorization: Basic " + base64.b64encode(pair).decode())
    for host in ("db", "localhost", "db.example.net"):
        assert not found(product, "https://" + f"{quote(user)}:{password}@{host}/")


def _pair_samples(user: str, password: str) -> tuple[str, str]:
    pair = f"{user}:{password}".encode()
    return (
        "Authorization: Basic " + base64.b64encode(pair).decode(),
        "postgres://" + f"{user}:{password}@db/app",
    )


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
def test_only_complete_variable_fields_are_references(classes: frozenset[str]) -> None:
    rules = Ruleset.local(classes=classes)
    for address in (
        "postgres://" + "$DB_USER:$DB_PASSWORD@$DB_HOST/app",
        "https://" + "oauth2:$GITLAB_TOKEN" + "@gitlab.com/acme/app.git",
    ):
        assert not found(rules, address)
    for reference in (
        "$DB_PASSWORD",
        "$1",
        "%NAME%",
        "%DB_PASSWORD%",
        "%(name)s",
        "#{name}",
        "{{ name }}",
        "$" + "{name}",
        "$SERVICE_BACKEND_V42",
        "%(SERVICE_BACKEND_V42)s",
    ):
        for sample in _pair_samples("app", reference):
            assert not found(rules, sample)
        assert not found(rules, 'token="' + reference + '"')
        address = "https://" + f"app:{reference}@gitlab.com/group"
        assert not found(rules, address)

        for sample in _pair_samples(reference, "test123"):
            assert found(rules, sample)
        for sample in _pair_samples(mixed(24), reference):
            assert found(rules, sample)
    if classes == STRICT:
        assert found(rules, "contact: $" + "developer" + "@gitlab.com")
    for composite in (
        "$NAME-tail",
        "$1tail",
        "$" + "{name}-tail",
        "%NAME%tail",
        "{{ name }}tail",
    ):
        for sample in _pair_samples("app", composite):
            assert found(rules, sample)


@pytest.mark.parametrize(
    "label",
    ["change-me", "your_password", "db-password", "mypassword", "insert_token_here"],
)
def test_product_password_labels(label: str) -> None:
    product = Ruleset.local(classes=PRODUCT)
    for sample in _pair_samples("app", label):
        assert not found(product, sample)
        assert found(Ruleset.local(), sample)
    for value in ("test123", "password123", "hunter2"):
        for sample in _pair_samples("app", value):
            assert found(product, sample)


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
def test_expression_pairs_and_literal_defaults(classes: frozenset[str]) -> None:
    rules = Ruleset.local(classes=classes)
    dollar = "$"
    for user, password, host in (
        (dollar + "{DB_USER}", dollar + "{DB_PASSWORD:-postgres}", "db:5432"),
        (dollar + "{DB_USER:-app}", dollar + "{DB_PASSWORD:-changeme}", "db:5432"),
        ("app", dollar + "{POSTGRES_PASSWORD:?missing}", "postgres"),
        ("{settings.DB_USER}", "{settings.DB_PASSWORD}", "{settings.DB_HOST}"),
        ("{user}", "{quote(password)}", "{host}"),
        (dollar + "{user}", dollar + "{encodeURIComponent(pass)}", dollar + "{host}"),
        (
            dollar + "{process.env.DB_USER}",
            dollar + "{process.env.DB_PASS}",
            dollar + "{process.env.DB_HOST}",
        ),
        ("$(DB_USER)", "$(DB_PASSWORD)", "db"),
        ("{app}", "{{ settings.get('PASSWORD') }}", "db"),
        ("app", "{pwd}", "db"),
    ):
        basic, dsn = _pair_samples(user, password)
        assert not found(rules, basic)
        assert not found(rules, dsn.replace("@db", "@" + host))
    for value in (mixed(24), "gh" + "p_" + word(36)):
        for operator in (":-", "-", ":=", " || ", " ?? ", " or "):
            for quoted in (value, repr(value)):
                field = dollar + "{DB_PASSWORD" + operator + quoted + "}"
                for user, password in (
                    (dollar + "{DB_USER}", field),
                    (field, "$OTHER"),
                ):
                    for sample in _pair_samples(user, password):
                        assert found(rules, sample)
        default = dollar + "{DB_PASSWORD:-" + value + "}"
        assert found(
            rules, "postgres://" + dollar + "{DB_USER}:" + default + "@db.acme.io/app"
        )


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
@pytest.mark.parametrize(
    ("user", "password"),
    [
        ("app", "{os.environ['PROD_DB_PASSWORD_01']}"),
        ("app", "{os.getenv('DB_PASSWORD_V2_PROD', 'postgres')}"),
        ("app", "{settings.get('DB_PASSWORD_V2_PROD', 'changeme')}"),
        ("app", "$" + '{process.env["PROD_DB_PASSWORD_01"]}'),
        ("app", '{{ index .Values "postgresPassword2026" }}'),
        ("app", r"{{ index .Values \"postgresPassword2026\" }}"),
        ("app", "$$" + "{DB_PASSWORD}"),
        ("$" + "{ENV}_" + "$" + "{DB_USER:-app}", "$" + "{DB_PASSWORD:-postgres}"),
        ("app", "pre_$" + "{DB_PASS}"),
        ("app", "$" + '{PW || process.env["PROD_DB_PASSWORD_01"]}'),
        ("app", "{pw or os.getenv('DB_PASSWORD_V2_PROD', 'postgres')}"),
        ("app", "$" + "{ENV}_" + "$" + "{DB_PASSWORD:-postgres}"),
        ("app", "$" + "{ENV}_" + "{{ index .Values 'postgresPassword2026' }}"),
    ],
    ids=[
        "subscript",
        "getenv",
        "get",
        "javascript",
        "index",
        "escaped",
        "compose",
        "compound-user",
        "prefix",
        "fallback-key",
        "fallback-getenv",
        "compound-password",
        "compound-index",
    ],
)
def test_template_lookups(classes: frozenset[str], user: str, password: str) -> None:
    rules = Ruleset.local(classes=classes)
    for sample in _pair_samples(user, password):
        assert not found(rules, sample)
    assert not found(rules, 'password = "' + password + '"')


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
@pytest.mark.parametrize("kind", ["basic", "connection"])
def test_login_default_uses_password_rule(classes: frozenset[str], kind: str) -> None:
    rules = Ruleset.local(classes=classes)

    def stops(password: str) -> bool:
        basic, dsn = _pair_samples("app", password)
        return bool(found(rules, basic if kind == "basic" else dsn))

    for operator in (":-", "-", ":=", "=", ":+", "+", " || ", " ?? ", " or "):
        for value in ("postgres", "password", "changeme", "app"):
            assert not stops("$" + "{PW" + operator + value + "}")
        for value in (
            "k9#mP" + "2$vL8xQ",
            "-".join(("correct", "horse", "battery", "staple")),
            "hunter" + "2",
            "x," + mixed(24),
            "x)" + mixed(24),
            "x]" + mixed(24),
        ):
            assert stops(value)
            for operand in (value, repr(value)):
                assert stops("$" + "{PW" + operator + operand + "}"), operator


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
@pytest.mark.parametrize(
    "template",
    [
        "$(echo VALUE)",
        "$(echo 'VALUE')",
        '{{ .Values.pw | default "VALUE" }}',
        "{{ default 'VALUE' .Values.pw }}",
        "{os.getenv('DB_PASSWORD_V2_PROD', 'VALUE')}",
        "{settings.get('PROD_DB_PASSWORD_01', 'VALUE')}",
        "{coalesce(pw, 'VALUE')}",
        "{coalesce(pw, VALUE)}",
        "{pw or os.getenv('DB_PASSWORD_V2_PROD', 'VALUE')}",
        "{'VALUE'}",
        "$" + "{ENV}_$" + "{PW:-VALUE}",
        "$$" + "{PW:-VALUE}",
        "$" + "{PW:-$" + "{OTHER:-VALUE}}",
    ],
)
def test_lookup_name_does_not_exempt_returned_value(
    classes: frozenset[str], template: str
) -> None:
    rules = Ruleset.local(classes=classes)
    for value, stop in (
        ("postgres", False),
        ("changeme", False),
        ("test" + "123", True),
        ("-".join(["three", "ordinary", "words"]), True),
        (mixed(24), True),
    ):
        field = template.replace("VALUE", value)
        for user, password in (("app", field), (field, "$OTHER")):
            for sample in _pair_samples(user, password):
                assert bool(found(rules, sample)) == stop


@pytest.mark.parametrize("classes", (STRICT, PRODUCT), ids=("strict", "product"))
def test_percent_encoded_key_in_template(classes: frozenset[str]) -> None:
    rules = Ruleset.local(classes=classes)
    encoded = "".join(f"%{ord(c):02X}" for c in "gh" + "p_" + word(36))
    for value in ("$" + "{PW:-" + encoded + "}", "{coalesce(pw,'" + encoded + "')}"):
        for host in ("localhost", "db", "db.example.com"):
            for pair in ("app:" + value, value + ":$OTHER"):
                assert found(rules, "postgres://" + pair + "@" + host + "/app")
