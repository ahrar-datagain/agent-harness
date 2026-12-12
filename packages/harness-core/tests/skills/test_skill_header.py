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


@pytest.mark.parametrize(
    "extra", ["<<: *a", "? hooks\n: a", "name: example", "description: more"]
)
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
        "false",
        "null",
        ".inf",
        "0xFF",
        "2011-02-03",
        "-12",
        "1.5",
        "[x]",
        "{a: b}",
        "*a",
        "!!str x",
        "a: b",
        "a # x",
        ">-\n  \n  ",
        "|\n   x\n  y",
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
        ("2025-03-03T19:00:00Z", None),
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
