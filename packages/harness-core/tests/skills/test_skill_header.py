"""The imported skill's two required text fields and opt-in boundaries."""

import pytest

from harness_core.skills import content


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("3D modelling helper", "3D modelling helper"),
        ("$100 + tax", "$100 + tax"),
        ("-based notes", "-based notes"),
        ("text\n  more", "text more"),
        ("'two\n  lines'", "two lines"),
        ("'it''s good'", "it's good"),
        (r'"one\ntwo"', "one\ntwo"),
        ('"a\\\n  b"', "ab"),
        ("text\nother: value", "text"),
        ('"true"', "true"),
        ("|\n  first\n  second", "first\nsecond\n"),
        (">-\n  first\n  second", "first second"),
        ("|2-\n    first\n  second", "  first\nsecond"),
        (">+2\n  first\n  second\n", "first second\n\n"),
        (
            ">\n  first\n\n  second\n    detail\n  third",
            "first\nsecond\n  detail\nthird\n",
        ),
        ("\n  a simple\n  sentence", "a simple sentence"),
        ("|-\n  a: b # literal", "a: b # literal"),
        ('"a: b # literal"', "a: b # literal"),
    ],
)
def test_text_values(value: str, expected: str) -> None:
    raw = f"---\nname: example\ndescription: {value}\n---\nBody"
    for text in (raw, raw.replace("\n", "\r\n")):
        description, _, issues = content.frontmatter(text, "example")
        assert not issues and description == expected


@pytest.mark.parametrize(
    "extra",
    [
        "license: open\ncompatibility: any\nversion: 2.0\nargument-hint: [note]\nuser-invocable: true\ndisable-model-invocation: false",
        "metadata:\n  name: other\n  notes:\n    - hooks: [one, two]\n    - description: false",
        "metadata: [\nhooks: nested\n]",
        "metadata: |\n  hooks: just text\n  name: another",
        "items:\n- name: other\n  allowed-tools: nested",
    ],
)
def test_skip_nested_fields(extra: str) -> None:
    description, _, issues = content.frontmatter(
        f"---\n{extra}\nname: example\ndescription: Fine\n---", "example"
    )
    assert not issues and description == "Fine"


@pytest.mark.parametrize(
    "extra", ["allowed-tools: []", "hooks:", "'hooks': none", r'"hoo\u006bs": null']
)
def test_unrequested_actions(extra: str) -> None:
    _, _, issues = content.frontmatter(
        f"---\nname: example\ndescription: Fine\n{extra}\n---", "example"
    )
    assert [(e.line, e.code) for e in issues] == [(4, "skill_automatic_action")]


@pytest.mark.parametrize("extra", ["<<: *a", "name: example", "description: more"])
def test_ambiguous_key(extra: str) -> None:
    _, _, issues = content.frontmatter(
        f"---\nname: example\ndescription: Fine\n{extra}\n---", "example"
    )
    assert (
        len(issues) == 1
        and issues[0].line == 4
        and issues[0].code == "skill_frontmatter"
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        "''",
        "[x]",
        "{a: b}",
        "*a",
        "a: b",
        ">-\n  \n  ",
    ],
)
def test_reject_ambiguous_values(value: str) -> None:
    _, _, issues = content.frontmatter(
        f"---\nname: example\ndescription: {value}\n---", "example"
    )
    assert (
        len(issues) == 1
        and issues[0].line == 3
        and issues[0].code == "skill_frontmatter"
    )


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("2026-01-03 notes", "2026-01-03 notes"),
        ("2025-03-03T19:00:00Z", "2025-03-03T19:00:00Z"),
        ("text\n- item", None),
        ("text\n  # comment\n  more", None),
    ],
)
def test_date_or_text(line: str, expected: str | None) -> None:
    value, _, issues = content.frontmatter(
        "---\nname: example\ndescription: " + line + "\n---", "example"
    )
    if expected is None:
        assert issues
    else:
        assert not issues and value == expected


def test_repeated_name_is_one_cause() -> None:
    _, _, issues = content.frontmatter(
        "---\nname: other\nname: example\ndescription: fine\n---", "example"
    )
    assert len(issues) == 1 and issues[0].reason == "repeated"


@pytest.mark.parametrize(
    "value",
    [
        "yes",
        "true",
        "false",
        "null",
        "~",
        "0xFF",
        ".inf",
        "2011-02-03",
        "2026-01-01",
        "1.2",
        "-12",
        "1.5",
        "=",
    ],
)
def test_literal_node_text(value: str) -> None:
    desc, _, issues = content.frontmatter(
        f"---\nname: example\ndescription: {value}\n---\n", "example"
    )
    assert desc == value and not issues


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('"hello\\ \n  world"', "hello  world"),
        ('\n  "hello\\\n  world"', "helloworld"),
        ('"Format C# and\n  #hashtag text"', "Format C# and #hashtag text"),
        ("'Format C# and\n  #hashtag text'", "Format C# and #hashtag text"),
        ("hello\r  world", "hello world"),
        ("hello\x85  world", "hello world"),
        ("hello\u2028  world", "hello\u2028world"),
        ("hello\u2029  world", "hello\u2029world"),
        ("!!str x", "x"),
        ("&anchor data", "data"),
    ],
)
def test_yaml_description(value: str, expected: str) -> None:
    desc, _, issues = content.frontmatter(
        f"---\nname: example\ndescription: {value}\n---\n", "example"
    )
    assert desc == expected and not issues


@pytest.mark.parametrize(
    "extra",
    [
        "metadata: [ 'a''[b' ]\nallowed-tools: Bash\nnote: closing ]",
        "base: &b {hooks: no}\n<<: *b",
        "base: &b {allowed-tools: [one]}\n<<: [*b]",
        "meta: &key hooks\n*key : no",
        "? hooks\n: a",
    ],
)
def test_effective_action_keys(extra: str) -> None:
    _, _, issues = content.frontmatter(
        "---\nname: example\ndescription: ok\n" + extra + "\n---", "example"
    )
    assert any(i.code == "skill_automatic_action" for i in issues)


@pytest.mark.parametrize(
    "extra",
    [
        "metadata: [ 'a''[b' ]\ndescription: hidden\nnote: closing ]",
        "metadata: [\n...\n]",
        "license: a\nlicense: b",
        "<<: &self {<<: *self}",
        'meta: "hello" # comment\n  more',
        "more: |\n   x\n  y",
    ],
)
def test_malformed_and_duplicate_headers(extra: str) -> None:
    _, _, issues = content.frontmatter(
        "---\nname: example\ndescription: ok\n" + extra + "\n---", "example"
    )
    assert any(i.code == "skill_frontmatter" for i in issues)


def test_escaped_flow_and_benign_merge() -> None:
    desc, _, issues = content.frontmatter(
        "---\nmetadata: [\n  'don''t ]',\n  'ok'\n]\nbase: &a {description: OK}\n<<: *a\nname: example\n---\n",
        "example",
    )
    assert desc == "OK" and not issues
