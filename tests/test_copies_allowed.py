"""What may go into the copy of unfinished work, and what is cut out of it."""

import json
import re
import time

import pytest
from tests.test_credential_text import BODY, KEY

from harness_core import copies_allowed, credential_text
from harness_core.copies_allowed import CUT, HINT, LINK, MAY, NO_TEXT, PART
from harness_core.errors import HarnessError

IN = """
a.py a.pyi a.ts a.tsx a.mts a.js a.jsx a.mjs a.cjs a.css a.scss a.sh a.toml a.yml a.yaml a.md a.sql A.PY
a.go a.rs a.java a.kt a.kts a.vue a.proto
Dockerfile dir/Makefile .github/workflows/ci.yml .harness.toml app/auth.py docs/env.md .prettierrc.js
"""
LOOSE = """
a.json a.txt a.csv a.tsv a.jsonl a.ndjson a.svg a.log a.lock a.html a.ipynb a.xml a.conf a.unheard-of
LICENSE .gitignore .python-version a. .py dir.py/file
"""
OUT = "a.xlsx a.pdf a.png a.zip a.gz a.dump a.sqlite3 a.db a.docx a.woff2 a.mp4 a.py.bak A.PDF"
SECRET = """
.env .env.example dir/.env.local .env.d/a.py .envrc .ENV id_rsa a.pem secrets.yml .ssh/a.py home/.ssh/known.sh
.aws/config.toml .gnupg/a.py x/.lead-instruments/run.py credentials.json
passwords.json creds.json conf/credentials.yaml api_credentials.json db-passwords.toml app.secrets.conf secrets.prod.json
prod.env.example secrets.yaml.example secrets.example.yaml credentials.json.sample prod.env.template .env.defaults
"""


@pytest.mark.parametrize("path", IN.split())
@pytest.mark.parametrize("meant", [True, False])
def test_text_and_code_goes_in(path: str, meant: bool) -> None:
    assert not copies_allowed.why_not(path, "100644", meant)


@pytest.mark.parametrize("path", LOOSE.split())
def test_other_text_goes_in_only_from_a_commit(path: str) -> None:
    """Of what is in no commit it is a list of what may, so also a kind that nobody has thought of stays out."""
    assert not copies_allowed.why_not(path, "100644", True)
    said = copies_allowed.why_not(path, "100644", False)
    assert said.endswith("a kind that goes in only from a commit")


@pytest.mark.parametrize("path", LOOSE.split())
def test_of_a_known_file_the_other_version_goes_in_unless_it_holds_rows(
    path: str,
) -> None:
    said = copies_allowed.why_not(path, "100644", False, known=True)
    data = path.endswith((".csv", ".tsv", ".log", ".jsonl", ".ndjson"))
    assert bool(said) == data
    # Nothing else changes because of it.
    for one in [*OUT.split(), *SECRET.split()]:
        its = copies_allowed.why_not(one, "100644", False)
        assert its and copies_allowed.why_not(one, "100644", False, True) == its


@pytest.mark.parametrize("path", OUT.split())
@pytest.mark.parametrize("meant", [True, False])
def test_some_kinds_stay_out_always(path: str, meant: bool) -> None:
    said = copies_allowed.why_not(path, "100644", meant)
    assert said.endswith("a kind that is never copied")


@pytest.mark.parametrize("path", SECRET.split())
@pytest.mark.parametrize("mode", ["100644", LINK])
@pytest.mark.parametrize("meant", [True, False])
def test_what_is_named_like_a_secret_stays_out(
    path: str, mode: str, meant: bool
) -> None:
    assert "its name says" in copies_allowed.why_not(path, mode, meant)


def test_a_path_that_holds_a_secret_stays_out() -> None:
    token = "ghp_" + "a1B2c3D4e5F6" * 3
    joined = (f"{one}{token}.py" for one in ("_", "__", "a_", "a__", "a-_", "a__b__"))
    for path in (f"{token}.py", f"a/{token}/b.py", *joined, f"a/__{token}/b.py"):
        assert token not in copies_allowed.safe(path), path
        for mode in ("100644", LINK, PART):
            assert copies_allowed.why_not(path, mode, True) == copies_allowed.SAID
    for path in (
        "docs/password.md",
        "token_refresh.py",
        "a" * 64 + ".py",
        "a/__init__.py",
        "__tests__/long_name_of_a_Test1.py",
    ):
        assert not copies_allowed.why_not(path, "100644", True)


@pytest.mark.parametrize(
    ("text", "out"),
    [
        ('{"color": {"red": "#ff0000"}, "space-2": "0.5rem"}', False),
        ('{"shadow": {"value": "0 1px 2px rgba(0, 0, 0, 0.05)"}}', False),
        (
            '{"font": "Inter, sans-serif", "ease": "cubic-bezier(0.4, 0, 0.2, 1)"}',
            False,
        ),
        ('{"github": "a1b2c3d4e5f6a7b8c9d0"}', True),
        ('{"family": "IBMPlexSansCondensedMedium"}', False),
        ('{"token": "Winter-26"}', True),
        ('["a1b2c3d4e5f6g7h8i9j0"]', True),
        ('{"key": "abcdefGHIJKLmnop4 for the shop"}', True),
        ("all:\n  - a1b2c3d4e5f6g7h8i9j0\n", True),
        ('{"tok": "abc123.def456.ghi789"}', True),
        ('{"val": "Ab3Cd4Ef5Gh6"}', True),
        ('{"tok": "v1.AbCdEfGhIjKlMnOpQrStUvWxYz"}', True),
        ('{"tok": "v1.kQxWvTbNmZpLrHsD"}', True),
        # Every piece of it could be a word, but words are not that short.
        ('{"tok": "v1.AbcDefGhiJkl"}', True),
        # Cut into short pieces by its own signs.
        ('{"tok": "v1.hjibpwXgq_AKWBlS"}', True),
        ('{"tok": "aXbqpLwRtk.QmZpwyTrgx.pWqkRtyLmn"}', True),
        ('{"font": "OpenSans-Regular", "b": "Open-Sans-Bold"}', False),
        ('{"size": "heading-h1-bold", "b": "spacing.2xs.mobile"}', False),
        ('{"red": "{color.backgroundPrimaryHover.default}"}', False),
        ('{"size": "space.2xL.value"}', False),
        ('{"is": "component.buttonPrimaryBackgroundColorHover.value"}', False),
        ('{"all": ["kim", "abcdefGHIJKLmnop4"]}', True),
        # A name of a value is none, and a value can lead to another one.
        ('{"color-gray-100-hover-state-2": "#a1b2c3d4"}', False),
        ('{"a1b2c3d4e5f6g7h8i9j0": "0.5rem"}', False),
        (
            '{"red": "{color.gray100.primary2.value}", "x": "color.gray.100.value"}',
            False,
        ),
        ("space:\n  - 12px\n  - condensed-bold-600\n", True),
        ('{"db": "' + "postgres://shop:" + "winter@db.example/shop" + '"}', True),
        ('{"key": "' + "ghp_" + "a1B2c3D4e5F6" * 3 + '"}', True),
    ],
)
def test_a_file_of_tokens_goes_in_if_it_is_about_a_design(text: str, out: bool) -> None:
    for path in ("tokens.json", "design/base.tokens.json", "token.yaml", "tokens.toml"):
        how = copies_allowed.way(path)
        found = copies_allowed.content(text.encode(), how)
        assert found == ((b"", HINT) if out else (text.encode(), ""))
    assert copies_allowed.way("tokens.css") == "program"


def test_the_search_in_a_file_of_tokens_grows_with_it_and_no_faster() -> None:
    for one in ("\n", " ", "- ", "'", ": ", "a", "-", "1a"):
        before = time.process_time()
        copies_allowed.content(("x" + one * 200_000).encode(), "tokens")
        assert time.process_time() - before < 2, one


@pytest.mark.parametrize(
    ("text", "left"),
    [
        # In a path the next folder is another name.
        ("app/auth/token:v1/handler.py", "app/auth/token:*/handler.py"),
        ("feature/password=Winter-26/x", "feature/password=*/x"),
        ("app/token:/x/y.py", "app/token:*/y.py"),
        ("app/auth/token:Ab12cd", "app/auth/token:*"),
        # Everywhere else the whole word goes, because a password can have one in it.
        ("password: Winter/26 now", "password: * now"),
        ("token:abc/def", "token:*"),
        ("see docs/auth.md, password: Winter/26", "see docs/auth.md, password: *"),
        ("https://h.example/a?token=ab1/cd2", "https://h.example/a?token=*"),
        ("https://h.example/token:ab1/cd2", "https://h.example/token:*"),
        ("a/b?token=ab1/cd2", "a/b?token=*"),
        ("work/password:abc" + "d" * 2_000 + "/x", "work/password:*/x"),
    ],
)
def test_how_much_of_a_doubtful_word_goes(text: str, left: str) -> None:
    said = copies_allowed.safe(text)
    assert re.sub(r"\[[a-z ]+ removed\]", "*", said) == left
    assert copies_allowed.safe(said) == said


def test_a_link_goes_in_as_where_it_leads_to_and_a_submodule_not_at_all() -> None:
    for meant in (True, False):
        assert not copies_allowed.why_not("data/report.pdf", LINK, meant)
        said = copies_allowed.why_not("vendor/lib.py", PART, meant)
        assert "a repository of its own" in said


@pytest.mark.parametrize(
    ("path", "how"),
    [
        ("a/b.SQL", "sql"),
        ("a.py", "program"),
        ("a.json", "text"),
        ("a.yml", "text"),
        ("a.sh", "text"),
        ("Dockerfile", "text"),
        (".py", "text"),
    ],
)
def test_how_a_file_is_read(path: str, how: str) -> None:
    assert copies_allowed.way(path) == how


@pytest.mark.parametrize(
    ("text", "program", "settings"),
    [
        ('password = "Winter-26"', True, True),
        ('login("kim", password="Winter-26")', True, True),
        ("'password': 'Winter-26',", True, True),
        ('password: str = "Winter-26"', True, True),
        ('API_KEY = "abc123xyz"', True, True),
        ("DB_PASSWORD=Winter-26", False, True),
        ("  db.password: Winter-26", False, True),
        ("export TOKEN=abc123xyz", False, True),
        ("password=Winter-26\r", False, True),
        ("password: Winter-26  # for the test", False, True),
        # The name of a value, a place where it stands, a sentence, and what somebody else has to fill in.
        ("password: str = field()", False, False),
        ("password = os.environ['DB_PASSWORD']", False, False),
        ('password = "password"', False, False),
        ('password = "${DB_PASSWORD1}"', False, False),
        ("DB_PASSWORD=${DB_PASSWORD1}", False, False),
        ("DB_PASSWORD=", False, False),
        ('token = "https://a.example/1"', False, False),
        ("password: must have 8 letters", False, False),
        ("# password", False, False),
    ],
)
def test_a_file_that_may_hold_a_password_goes_in_and_is_named(
    text: str, program: bool, settings: bool
) -> None:
    data = f"a = 1\n{text}\nb = 2\n".encode()
    assert credential_text.perhaps(data.decode(), True) == program
    assert credential_text.perhaps(data.decode(), False) == settings
    assert copies_allowed.content(data, "program") == (data, MAY if program else "")
    # The rule for sentences takes these two for a password. It costs a line in a list.
    may = settings or text in ("password: str = field()", 'password = "password"')
    assert copies_allowed.content(data, "text") == (data, MAY if may else "")


@pytest.mark.parametrize(
    ("path", "text", "may"),
    [
        ("notes.md", "The staging password is Xk9#mP2q!", True),
        ("deploy.sh", "export DB_PASS=RealPass#9876", True),
        ("notes.txt", "login: kim / RealPass#9876", True),
        (
            "a.sql",
            "-- the password is Xk9#mP2q!\nCREATE TABLE a (password text);",
            True,
        ),
        ("a.sql", "CREATE TABLE a (password text NOT NULL, token uuid);", False),
        (
            "notes.md",
            "The password is stored in the vault, see `docs/vault.md`.",
            False,
        ),
        ("run.sh", 'export DB_PASS="$OTHER"\nPASS=$1', False),
        # In a program such words are mostly names, so there only what stands in quotes counts.
        ("a.py", "password = get_password()", False),
        ("a.ts", "const password = req.body.password;", False),
    ],
)
def test_a_password_in_a_sentence_or_a_script_is_named(
    path: str, text: str, may: bool
) -> None:
    data = f"{text}\n".encode()
    how = copies_allowed.way(path)
    assert copies_allowed.content(data, how) == (data, MAY if may else "")


def test_the_search_for_a_password_grows_with_the_text_and_no_faster() -> None:
    for line in ("a" * 80, 'password="', "password " * 9, "token=" + "x" * 70):
        begin = time.process_time()
        copies_allowed.content(((line + " ") * 5_000).encode(), "text")
        copies_allowed.content(((line + "\n") * 5_000).encode(), "text")
        assert time.process_time() - begin < 5, line


def test_the_search_for_rows_grows_with_the_text_and_no_faster() -> None:
    for one in (
        "(",
        "()",
        "select ",
        "select '' ",
        "1 ",
        "view ",
        "(select 1 from ",
        ")",
        "/* ",
        "$a$ $b$ ",
        "'",
        "`",
        "create ",
        "create table ",
        "update a . b ",
        "as  ",
        "\n",
    ):
        begin = time.process_time()
        for before in ("create view v as ", "begin ", "create table t as "):
            text = before + one * (290_000 // len(one))
            copies_allowed.content(text.encode(), "sql")
        assert time.process_time() - begin < 3, one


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
        # A view can be made of rows too. One that asks a table has none, and neither has one that only calls something.
        ("CREATE VIEW v AS SELECT 'row 1', 2;", False),
        ("create or replace view v (a) as select 7;", False),
        ("CREATE MATERIALIZED VIEW v AS SELECT E'row 1' AS a;", False),
        ("CREATE VIEW v AS SELECT a FROM b UNION ALL SELECT 'row 1';", False),
        ("CREATE VIEW v AS SELECT 'row 1' UNION ALL SELECT a FROM b;", False),
        ("CREATE VIEW v AS WITH x AS (SELECT 'kim' AS a) SELECT a FROM x;", False),
        ("CREATE VIEW v AS SELECT 'row 1' FROM dual;", False),
        ("CREATE RULE r AS ON UPDATE TO a DO ALSO INSERT INTO b SELECT 'x';", False),
        # Nobody tells a value in a condition from one in a row. So any keeps it out, except 0 and 1.
        ("CREATE VIEW v AS SELECT a, 'x' AS b FROM c;", False),
        ("CREATE VIEW v AS SELECT a FROM c WHERE d > 5;", False),
        ("CREATE VIEW v AS SELECT coalesce(a, 0) FROM c WHERE d = 1 LIMIT 1;", True),
        ("CREATE VIEW v AS SELECT 10;", False),
        ("CREATE VIEW v AS SELECT 1.5;", False),
        ("CREATE VIEW v AS SELECT a FROM unnest(ARRAY['kim', 'jo']) a;", False),
        (
            "CREATE VIEW v AS SELECT * FROM jsonb_to_recordset('[{}]') AS x(a int);",
            False,
        ),
        ("CREATE VIEW v AS SELECT * FROM b, string_to_table('kim,jo', ',');", False),
        ("CREATE VIEW v AS SELECT * FROM generate_series(1, 7);", False),
        ("CREATE VIEW v AS SELECT 'kim' FROM sys.dual;", False),
        ("CREATE VIEW v AS SELECT 'kim' FROM \"dual\";", False),
        ("ALTER VIEW v AS SELECT 'kim';", False),
        ("CREATE VIEW v AS SELECT $$kim$$ FROM b;", False),
        ('CREATE VIEW "v" AS SELECT "a"."b" FROM "c" AS "a";', True),
        ("CREATE VIEW `v` AS SELECT `a`.`b` FROM `c` AS `a`;", True),
        # Some databases take a name that nothing has for a text.
        ('CREATE VIEW v AS SELECT "Kim Doe", "123-45";', False),
        ("COMMENT ON VIEW v IS 'x'; DROP VIEW v; ALTER VIEW v RENAME TO w;", True),
        ("GRANT SELECT ON a TO 'kim'@'h'; REVOKE ALL ON VIEW v FROM b;", True),
        # What stands behind the word that says what is made can be a name.
        ("CREATE TYPE event AS ENUM ('a'); CREATE TABLE rule (a int DEFAULT 7);", True),
        ("CREATE INDEX i ON event (a) WHERE b = 'x';", True),
        # A rule and a trigger can hold a program.
        ("CREATE RULE r AS ON INSERT TO a DO ALSO UPDATE b SET c = d;", False),
        ("CREATE RULE r AS ON DELETE TO a DO INSTEAD NOTHING;", True),
        (
            "CREATE TRIGGER t AFTER INSERT ON a BEGIN INSERT INTO b SELECT c FROM d; END;",
            False,
        ),
        (
            "CREATE TRIGGER t AFTER INSERT ON a BEGIN UPDATE b SET c = 'kim'; END;",
            False,
        ),
        ("CREATE TRIGGER t AFTER INSERT ON a EXECUTE FUNCTION f('kim');", False),
        ("BEGIN UPDATE b SET c = 'kim'; END;", False),
        ("BEGIN TRANSACTION ISOLATION LEVEL SERIALIZABLE, READ ONLY; END;", True),
        (
            "CREATE TABLE a (b int REFERENCES c ON UPDATE SET NULL ON DELETE SET NULL);",
            True,
        ),
        (
            "CREATE TABLE a (b int REFERENCES c ON UPDATE CASCADE ON DELETE SET NULL);",
            True,
        ),
        ("CREATE PACKAGE p AS a varchar2(9) := 'kim';", False),
        # A table made from a question, also without the word between them.
        ("CREATE TABLE a SELECT 'kim', '123';", False),
        ("CREATE TABLE a AS TABLE b;", False),
        ("CREATE TABLE a AS EXECUTE b('kim');", False),
        ('CREATE TABLE "a" SELECT "kim";', False),
        ("GRANT SELECT ON TABLE a TO b;", True),
        # Some have no sign between two statements.
        ("DROP TABLE a\nGO\nUPDATE b SET c = 'kim'\nGO\n", False),
        ("DROP TABLE a\nGO\nEXEC b 'kim'\nGO\n", False),
        ("BEGIN EXEC b 'kim'; END;", False),
        ("DROP TABLE a\nUPDATE dbo.[b] SET c = 'kim'", False),
        ("CREATE INDEX i ON a (b)\nINSERT INTO c SELECT 'kim' FROM d", False),
        ("DROP TABLE a\nSELECT 'kim' AS b INTO c", False),
        ("CREATE INDEX i ON a (b)\nSELECT 'kim' AS b INTO c", False),
        ("GRANT SELECT ON a TO b\nSELECT 'kim' AS b INTO c", False),
        ("CREATE TYPE a AS ENUM ('b')\nSELECT 'kim' AS b INTO c", False),
        ("GRANT SELECT (a, b), UPDATE ON c TO 'kim'@'h';", True),
        ("CREATE TABLE a (b int)\nGO\nCREATE INDEX i ON a (b)\nGO\n", True),
        # One sign too few or too many, and everything behind it changes places.
        (
            "COMMENT ON TABLE a IS 'user's table';\nINSERT INTO b VALUES ('kim', '12');",
            False,
        ),
        (
            "COMMENT ON TABLE a IS 'the users' table';\nINSERT INTO b VALUES ('O'Neil');",
            False,
        ),
        (
            "CREATE TABLE a (b text DEFAULT 'it's');\nINSERT INTO b VALUES ('kim', '12');",
            False,
        ),
        ("COMMENT ON TABLE a IS 'users' ';\nCREATE VIEW v AS SELECT 'kim' ' '", False),
        (
            "COMMENT ON TABLE a IS 'the users' table';\nINSERT INTO b VALUES ('+49 1' ');",
            False,
        ),
        ("COMMENT ON TABLE a IS 'user's';\nCALL f('kim', 'jo's');", False),
        ("CREATE VIEW v AS SELECT 'kim, jo, bo", False),
        ('CREATE VIEW v AS SELECT "kim, jo, bo', False),
        ('ALTER TABLE "a RENAME TO b;\nALTER TABLE " ADD c int;', False),
        ("CREATE TABLE a (b int); /* INSERT INTO a VALUES ('kim')", False),
        ("CREATE TABLE a (b int); /*/ INSERT INTO a VALUES ('kim')", False),
        ("/* a */ CREATE TABLE a (b int); /**/", True),
        # For the database that writes it this is no comment.
        ("/*!50001 CREATE VIEW v AS SELECT 'kim' */;", False),
        ("COMMENT ON TABLE a IS 'one; two, and\nthe user''s';", True),
        ("CREATE VIEW v AS SELECT now() AS a, current_user AS b;", True),
        (
            "CREATE MATERIALIZED VIEW v AS SELECT a.b FROM a JOIN (SELECT c FROM d) e ON true;",
            True,
        ),
        ("CREATE POLICY p ON a USING ((SELECT auth.role()) = 'admin');", True),
        ("CREATE POLICY p ON a USING (b = (SELECT 1));", True),
        ("COPY a FROM stdin;\n1\n\\.\n", False),
        ("\\copy a from 'a.csv'", False),
        ("DO $$ BEGIN INSERT INTO a VALUES (1); END $$;", False),
        (
            "CREATE FUNCTION f() RETURNS int AS $x$ INSERT INTO a VALUES (1) $x$ LANGUAGE sql;",
            False,
        ),
        ("UPDATE a SET b = 'x';", False),
        # A stroke before the sign ends the text in one database and not in another. Between them can lie anything.
        ("COMMENT ON TABLE a IS E'it\\'s';", True),
        ("COMMENT ON TABLE a IS E'\\'';\nCOPY b FROM stdin;\nkim\t1\n\\.\n--'", False),
        (
            "COMMENT ON TABLE a IS 'it\\'s';\nCOPY b FROM stdin;\nkim\t1\n\\.\n--'",
            False,
        ),
        ("COMMENT ON TABLE a IS 'C:\\';", False),
        # The body of a function can stand between single signs too, or behind BEGIN ATOMIC.
        (
            "CREATE FUNCTION f() RETURNS int AS 'INSERT INTO a VALUES (1)' LANGUAGE sql;",
            False,
        ),
        (
            "create or replace procedure p() language sql as 'insert into a values (1)';",
            False,
        ),
        ("CREATE TRIGGER t AFTER INSERT ON a EXECUTE FUNCTION f();", True),
        ("CREATE INDEX i ON a (b); COMMENT ON FUNCTION f IS 'x';", True),
        ("SELECT 1;", False),
        ("", True),
    ],
)
def test_sql_goes_in_only_if_it_brings_no_rows(sql: str, fine: bool) -> None:
    assert copies_allowed.only_defines(sql) == fine
    data, said = copies_allowed.content(sql.encode(), "sql")
    assert (data == sql.encode() and not said) if fine else (data == b"" and said)
    # The same words elsewhere are code or a text about it.
    assert copies_allowed.content(sql.encode(), "text") == (sql.encode(), "")


def test_a_large_file_for_a_database_stays_out() -> None:
    many = "CREATE TABLE a (b int);\n" * 20_000
    assert copies_allowed.content(many.encode(), "sql") == (
        b"",
        "sql that may hold data",
    )


@pytest.mark.parametrize("data", [b"\xff\xfe", b"a\0b", "ü".encode("latin-1")])
def test_what_is_no_text_stays_out(data: bytes) -> None:
    assert copies_allowed.content(data, "text") == (b"", NO_TEXT)


def test_a_secret_is_cut_out_and_the_rest_stays() -> None:
    address = "postgres://shop:" + "tr0ub4dor-and-3" + "@db.example/shop"
    code = f'A = """{KEY}"""\nURL = "{address}"\npassword: str = field()\n'
    data, said = copies_allowed.content(code.encode(), "program")
    text = data.decode()
    assert said.startswith(CUT) and "private key" in said
    assert not [line for line in (*BODY, "tr0ub4dor") if line[:12] in text]
    assert text.endswith("password: str = field()\n") and "db.example/shop" in text
    # What was cut out once has nothing more to cut out.
    assert copies_allowed.content(data, "program") == (data, "")
    # One that only may be there is said of what is left.
    more = code + 'token = "Winter-26"\n'
    assert copies_allowed.content(more.encode(), "program")[1] == f"{said}, {MAY}"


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
