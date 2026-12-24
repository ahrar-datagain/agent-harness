"""What may go into the copy of unfinished work, and what is cut out of it."""

import json

import pytest
from tests.test_credential_text import BODY, KEY

from harness_core import copies_allowed, credential_text
from harness_core.copies_allowed import CUT, LINK, NO_TEXT, PART
from harness_core.errors import HarnessError

IN = """
a.py a.pyi a.ts a.tsx a.mts a.js a.jsx a.mjs a.cjs a.css a.scss a.sh a.toml a.yml a.yaml a.md a.sql A.PY
Dockerfile dir/Makefile .github/workflows/ci.yml .harness.toml app/auth.py docs/env.md .prettierrc.js
"""
OUT = """
a.json a.txt a.csv a.tsv a.xlsx a.pdf a.png a.svg a.zip a.gz a.dump a.sqlite3 a.log a.lock a.html a.ipynb a.xml
LICENSE .gitignore .python-version a.py.bak a. .py dir.py/file
"""
SECRET = """
.env .env.example dir/.env.local .env.d/a.py .envrc .ENV id_rsa a.pem secrets.yml .ssh/a.py home/.ssh/known.sh
.aws/config.toml .gnupg/a.py x/.lead-instruments/run.py credentials.json
"""


@pytest.mark.parametrize("path", IN.split())
def test_text_and_code_goes_in(path: str) -> None:
    assert not copies_allowed.why_not(path, "100644")


@pytest.mark.parametrize("path", OUT.split())
def test_every_other_kind_stays_out(path: str) -> None:
    """Also one that nobody has thought of. It is a list of what may."""
    assert copies_allowed.why_not(path, "100644").endswith(
        "a kind that is never copied"
    )


@pytest.mark.parametrize("path", SECRET.split())
@pytest.mark.parametrize("mode", ["100644", LINK])
def test_what_is_named_like_a_secret_stays_out(path: str, mode: str) -> None:
    assert "its name says" in copies_allowed.why_not(path, mode)


def test_a_link_goes_in_as_where_it_leads_to_and_a_submodule_not_at_all() -> None:
    assert not copies_allowed.why_not("data/report.pdf", LINK)
    assert "a repository of its own" in copies_allowed.why_not("vendor/lib.py", PART)


@pytest.mark.parametrize(
    ("sql", "fine"),
    [
        (
            "CREATE TABLE a (b int);\n-- INSERT INTO a VALUES (1);\nALTER TABLE a ADD c text;",
            True,
        ),
        ("begin; create index i on a (b); commit;", True),
        ("CREATE TABLE a PARTITION OF b FOR VALUES FROM (1) TO (2);", True),
        ("COMMENT ON TABLE a IS 'insert; values (1)';", True),
        ("INSERT INTO a VALUES (1);", False),
        ("CREATE TABLE a (b int); INSERT INTO a VALUES (1);", False),
        ("CREATE TABLE a AS SELECT 1;", False),
        ("CREATE TABLE a AS (VALUES (1));", False),
        ("CREATE TABLE a AS WITH x AS (SELECT 1) SELECT * FROM x;", False),
        ("CREATE VIEW v AS VALUES ('A', 1);", False),
        ("COPY a FROM stdin;\n1\n\\.\n", False),
        ("\\copy a from 'a.csv'", False),
        ("DO $$ BEGIN INSERT INTO a VALUES (1); END $$;", False),
        (
            "CREATE FUNCTION f() RETURNS int AS $x$ INSERT INTO a VALUES (1) $x$ LANGUAGE sql;",
            False,
        ),
        ("UPDATE a SET b = 'x';", False),
        ("SELECT 1;", False),
        ("", True),
    ],
)
def test_sql_goes_in_only_if_it_brings_no_rows(sql: str, fine: bool) -> None:
    assert copies_allowed.only_defines(sql) == fine
    data, said = copies_allowed.content(sql.encode(), True)
    assert (data == sql.encode() and not said) if fine else (data == b"" and said)
    # The same words elsewhere are code or a text about it.
    assert copies_allowed.content(sql.encode(), False) == (sql.encode(), "")


def test_a_large_file_for_a_database_stays_out() -> None:
    many = "CREATE TABLE a (b int);\n" * 20_000
    assert copies_allowed.content(many.encode(), True) == (
        b"",
        "sql that may hold data",
    )


@pytest.mark.parametrize("data", [b"\xff\xfe", b"a\0b", "ü".encode("latin-1")])
def test_what_is_no_text_stays_out(data: bytes) -> None:
    assert copies_allowed.content(data, False) == (b"", NO_TEXT)


def test_a_secret_is_cut_out_and_the_rest_stays() -> None:
    address = "postgres://shop:" + "tr0ub4dor-and-3" + "@db.example/shop"
    code = f'A = """{KEY}"""\nURL = "{address}"\npassword: str = field()\n'
    data, said = copies_allowed.content(code.encode(), False)
    text = data.decode()
    assert said.startswith(CUT) and "private key" in said
    assert not [line for line in (*BODY, "tr0ub4dor") if line[:12] in text]
    assert text.endswith("password: str = field()\n") and "db.example/shop" in text
    # What was cut out once has nothing more to cut out.
    assert copies_allowed.content(data, False) == (data, "")


def test_places_that_touch_are_one() -> None:
    found = credential_text.Found
    places = [found(5, 9, "b", True), found(0, 3, "a", True), found(3, 4, "c", True)]
    places += [found(6, 7, "d", True)]
    joined = credential_text.joined(places)
    assert joined == [found(0, 4, "a", True), found(5, 9, "b", True)]
    assert credential_text.without("0123456789", joined) == "[a removed]4[b removed]9"


def test_what_is_only_likely_in_a_sentence_stays_in_code() -> None:
    for code in ("password: str", 'token = "short"', json.dumps({"code": 123456})):
        assert not credential_text.in_code(code)


@pytest.mark.parametrize(
    "raw",
    [
        {"path": []},
        {"paths": "a"},
        {"paths": [1]},
        {"lines": [""]},
        {"old": ["keep"]},
        {"old": ["refs/heads"]},
        {"file_mb": 0},
        {"file_mb": True},
        {"piece_mb": "1"},
        {"piece_mb": 1e9},
    ],
)
def test_a_wrong_setting_is_refused_by_its_name(raw: dict[str, object]) -> None:
    with pytest.raises(HarnessError, match="workspace_policy_invalid") as told:
        copies_allowed.validate(raw)
    assert told.value.detail["key"] == f"copies.{next(iter(raw))}"


def test_the_settings_of_a_project() -> None:
    said = copies_allowed.validate(
        {"old": ["refs/keep/"], "file_mb": 1, "paths": ["a/*.json"]}
    )
    assert (said.old, said.file_mb, said.piece_mb) == (("refs/keep/",), 1.0, 100)
    assert copies_allowed.validate({}) == copies_allowed.Settings()
    assert not copies_allowed.too_large(2_000_000, 2)
    assert (
        copies_allowed.too_large(2_600_000, 2)
        == "2.6 MB, more than the 2 MB that go in"
    )
