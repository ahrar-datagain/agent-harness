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
