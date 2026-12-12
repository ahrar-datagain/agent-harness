"""Coordinates are original string indices, including for non-ASCII text and CRLF."""

import pytest

from harness_core.markdown import mask_code, spans


@pytest.mark.parametrize(
    ("text", "destinations"),
    [
        (
            "[one](dir/a_(b).md) ![two](<dir/file name.md> 'title')",
            ["dir/a_(b).md", "dir/file name.md"],
        ),
        ('[id]: <target.md> "heading"\n[id2]: path.md\n', ["target.md", "path.md"]),
        (r"\[no](bad) [yes](a\(b\))", [r"a\(b\)"]),
        ("`[name](bad)` [`label`](good)", ["good"]),
        ("[open](bad\n\n[ok](end)", ["end"]),
        ("[outer [inner]](a(b)c 'tip')", ["a(b)c"]),
        ('<https://example.test/a> [a](b "text")', ["https://example.test/a", "b"]),
        ("[label](\n  relative.md\n)", ["relative.md"]),
        ('[a](<a(b> "quoted )") [b](b)', ["a(b", "b"]),
        ("[a](a 'quoted (') [b](<a)b>)", ["a", "a)b"]),
        (r'[a](<x\>a(b> "title \" (")', [r"x\>a(b"]),
        ('"[x](a)" and <https://example.test/a>', ["a", "https://example.test/a"]),
        ("[a](a(b)c 'line\n( title')", ["a(b)c"]),
        ('[a](bad "unclosed (\n\n[b](b)', ["b"]),
    ],
)
def test_destinations(text: str, destinations: list[str]) -> None:
    assert [
        text[s.start : s.end] for s in spans(text) if s.kind == "link"
    ] == destinations


def test_source_offsets_and_masks() -> None:
    text = "é🐝\r\n> ``one ` two`` [a](b)\r\n> ~~~py\r\n> [b](bad)\r\n> ~~~\r\nend"
    items = spans(text)
    assert items == tuple(sorted(items, key=lambda span: span.start))
    assert {s.kind for s in items} == {"blockquote", "inline_code", "link", "fence"}
    assert [text[s.start : s.end] for s in items if s.kind == "inline_code"] == [
        "``one ` two``"
    ]
    assert [text[s.start : s.end] for s in items if s.kind == "link"] == ["b"]
    masked = mask_code(text)
    assert len(text) == len(masked)
    assert masked.startswith("é🐝\r\n> ") and "[a](b)" in masked and "bad" not in masked
    assert masked.endswith("\r\nend") and masked.count("\r\n") == 5


@pytest.mark.parametrize(
    ("text", "visible"),
    [
        ("```txt\nx\n```\nend", "end"),
        ("~~~\n> literal\n[x](bad)\n~~~\nend", "end"),
        ("~~~\nx\n~~~~\nend", "end"),
        ("````\nx\n```\ny", ""),
        ("- ```\n  x\n  ```\nend", "-end"),
        ("    [x](bad)\n\tx\nend", "end"),
        ("word\n    continued", "wordcontinued"),
        ("go `one\ntwo` end", "goend"),
        ("a `open ``closed``", "a`open"),
        ("`no\n\nmatch`", "`nomatch`"),
        (r"\`one` and `two`", r"\`onetwo`"),
        ("> ~~~\n> [x](bad)\nend", ">end"),
    ],
)
def test_code_boundaries(text: str, visible: str) -> None:
    assert "".join(mask_code(text).split()) == visible


def test_dense_unclosed_markup() -> None:
    text = "[a](" * 10000 + "`one`"
    assert mask_code(text).endswith("     ")
    assert len(spans(text)) == 1


def test_reference_use_and_definition_labels() -> None:
    text = r"[file][missing-ref] [other][] ![img][a\]b]" + "\n[other]: ./ok\n"
    assert [(s.kind, text[s.start : s.end]) for s in spans(text)] == [
        ("reference", "other"),
        ("definition", "other"),
        ("link", "./ok"),
    ]


def test_comment_boundaries_and_mask() -> None:
    text = "<!-- [x](bad)\r\n` code --> [live](ok)\n`<!-- x -->`"
    items = spans(text)
    assert [(s.kind, text[s.start : s.end]) for s in items] == [
        ("comment", "<!-- [x](bad)\r\n` code -->"),
        ("link", "ok"),
        ("inline_code", "`<!-- x -->`"),
    ]
    assert "bad" not in mask_code(text) and "[live](ok)" in mask_code(text)
    assert mask_code(text).count("\r\n") == 1
    assert [s.kind for s in spans("~~~\n<!--\n~~~\n[x](ok)")] == ["fence", "link"]
    assert [s.kind for s in spans("<!--\n~~~\n-->\n[x](ok)")] == ["comment", "link"]


def test_escaped_openers_and_raw_destinations() -> None:
    from harness_core import markdown

    text = r"\[plain][no] \`[x](a\(b\))\` `[bad](gone)` \\[yes](ok) [x]\[no]"
    assert [text[s.start : s.end] for s in spans(text) if s.kind == "link"] == [
        r"a\(b\)",
        "ok",
    ]
    assert not [s for s in spans(text) if s.kind == "reference"]
    assert markdown.unescape(r"a\(b\)\q\\c\]") == "a(b)\\q\\c]"
    assert markdown.unescape(r"\\(") == r"\("


@pytest.mark.parametrize("marker", ["1.", "12)", "  *", "-", "> +"])
def test_initial_list_code_uses_one_separator_column(marker: str) -> None:
    text = marker + "     [code](hidden)\r\n"
    assert [(s.start, s.end) for s in spans(text) if s.kind == "indented_code"] == [
        (len(marker) + 1, len(text))
    ]
    assert [s for s in spans(text) if s.kind == "link"] == []
    prose = marker + "    [prose](visible)\r\n"
    assert [prose[s.start : s.end] for s in spans(prose) if s.kind == "link"] == [
        "visible"
    ]


@pytest.mark.parametrize(
    ("text", "visible"),
    [
        ("1.     first\n       more\n   prose", "1.prose"),
        ("- prose\n-      code\n- other", "-prose--other"),
        ("-     first\n\n      more\n  prose", "-prose"),
        ("-\t\tcode\n-\ttext", "--text"),
        ("1.\t  prose", "1.prose"),
        ("paragraph\n1.     code", "paragraph1."),
        ("paragraph\n2.     prose", "paragraph2.prose"),
    ],
)
def test_list_code_boundaries(text: str, visible: str) -> None:
    assert "".join(mask_code(text).split()) == visible


def test_only_defined_references() -> None:
    text = (
        r"[go][A\]B] [not][defined] [use][  case   fold ]"
        + "\n"
        + r"[a\]b]: filename.md"
        + "\n[case fold]: ../file.md"
    )
    assert [text[s.start : s.end] for s in spans(text) if s.kind == "reference"] == [
        r"A\]B",
        "  case   fold ",
    ]
