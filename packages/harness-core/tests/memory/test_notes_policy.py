"""Reading one note and the `[memory]` policy table. Every note here is synthetic."""

from pathlib import Path
from typing import Any

import pytest

from harness_core import workspace_policy
from harness_core.errors import HarnessError
from harness_core.memory import notes, policy

NESTED = """---
name: build-cache
description: Keep the build cache outside the checkout: it survives a clean
metadata:
  node_type: memory
  type: feedback
  modified: 2026-12-02T03:08:14.129Z
---

# Build cache

See [[release-steps]] and [the gate](gate-notes.md#top). Fixed in `packages/core/cache.py` and src/old/cache.py.
"""


def test_nested_and_top_level_type_are_both_read_and_nested_wins() -> None:
    nested = notes.parse(NESTED, stem="file-stem")
    assert (nested.name, nested.type) == ("build-cache", "feedback")
    # A strict YAML parser rejects this description (a second colon); the line reader keeps it whole.
    assert (
        nested.description
        == "Keep the build cache outside the checkout: it survives a clean"
    )
    assert nested.heading == "Build cache"
    assert nested.modified == 1796180894
    top = notes.parse('---\nname: "quoted name"\ntype: Reference\n---\nbody', stem="x")
    assert (top.name, top.type, top.body) == ("quoted name", "reference", "body")
    both = notes.parse(
        "---\nname: n\ntype: project\nmetadata:\n  type: user\n---\n", stem="x"
    )
    assert both.type == "user"


@pytest.mark.parametrize(
    "text",
    [
        "# Only a heading\n\nBody text.",
        "---\nname: never closed\ntype: project\n\n# Only a heading\n\nBody text.",
    ],
)
def test_a_note_without_a_closed_frontmatter_block_is_still_a_note(text: str) -> None:
    note = notes.parse(text, stem="plain-note")
    assert (note.name, note.type) == ("plain-note", notes.UNKNOWN)
    assert note.description == "Only a heading" and note.modified is None
    assert "Body text." in note.body


def test_description_falls_back_to_the_first_line_and_odd_bytes_are_tolerated() -> None:
    note = notes.parse("\ufeffFirst line of text.\r\nSecond.", stem="s")
    assert note.description == "First line of text."
    crlf = notes.parse(
        "---\r\nname: win\r\nmetadata:\r\n  type: project\r\n---\r\nBody", stem="s"
    )
    assert (crlf.name, crlf.type, crlf.body) == ("win", "project", "Body")
    assert notes.parse("---\nname: n\ntype: sticky\n---\n", stem="s").type == "unknown"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-02T03:08:14Z", 1796180894),
        ("2026-12-02T08:38:14+05:30", 1796180894),
        ("2026-12-02T03:08:14", 1796180894),
        ("last tuesday", None),
    ],
)
def test_modified_is_read_as_utc_seconds_or_absent(
    value: str, expected: int | None
) -> None:
    text = f"---\nname: n\nmetadata:\n  modified: {value}\n---\n"
    assert notes.parse(text, stem="s").modified == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (NESTED, (2, 3)),
        ("---\nname:\ndescription: ''\n---\n\ntext\n# Heading\n", (0, 7)),
        ("---\nname: a\n---\n\nfirst line\nsecond\n", (2, 5)),
        ("\ufeff# Only a heading\r\n\r\nBody", (0, 1)),
        ("---\nname: never closed\n\nbody line", (0, 1)),
        ("", (0, 0)),
    ],
)
def test_the_lines_a_name_and_description_come_from(
    text: str, expected: tuple[int, int]
) -> None:
    assert notes.source_lines(text) == expected
    note = notes.parse(text, stem="stem")
    lines = text.replace("\r\n", "\n").split("\n")
    if expected[1]:
        assert note.description in lines[expected[1] - 1]
    if expected[0]:
        assert note.name in lines[expected[0] - 1]


def test_links_and_cited_files() -> None:
    note = notes.parse(NESTED, stem="s")
    assert note.link_count == 2
    assert set(note.targets) == {"release-steps", "gate-notes.md"}
    assert note.cites == ("packages/core/cache.py", "src/old/cache.py")
    text = (
        "[[a|label]] [[b#part]] [x](<c d.md>) https://example.test/docs/page.html "
        "`settings.toml` ./tools/run.sh ~/notes/todo.txt and/or"
    )
    other = notes.parse(text, stem="s")
    assert set(other.targets) == {"a", "b"}
    assert other.cites == ("tools/run.sh", "~/notes/todo.txt", "settings.toml")


def test_cited_files_are_capped_and_the_real_count_is_kept() -> None:
    body = " ".join(f"src/mod{i}/file.py" for i in range(notes.MAX_CITES + 9))
    note = notes.parse(body, stem="s")
    assert len(note.cites) == notes.MAX_CITES
    assert note.cites_total == notes.MAX_CITES + 9


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("api-token-rotation.md", True),
        ("Deploy_Secrets.md", True),
        ("db-password-reset.md", True),
        ("signing-key.md", True),
        (".env.md", True),
        ("monkey-patching.md", False),
        ("keyboard-shortcuts.md", False),
        ("release-steps.md", False),
        # Inside a subfolder the leak engine's own rules about folders apply as well.
        ("topic/release-steps.md", False),
        ("topic/api-token.md", True),
        (".aws/regions.md", True),
    ],
)
def test_credential_looking_names(name: str, expected: bool) -> None:
    assert notes.credential_named(name) is expected


# Every credential-shaped value in these tests is put together at run time, so that no line of this file is
# itself shaped like a credential.
VALUE = "Summer" + "2026" + "!x"
DSN = "postgres://" + "svc_reader:" + "Xk29vQmB7tLp4Zs" + "@db.internal.test:5432/app"
BLOCK = [
    "-----BEGIN " + "RSA PRIVATE KEY" + "-----",
    "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC",
    "-----END " + "RSA PRIVATE KEY" + "-----",
]


@pytest.mark.parametrize(
    "line",
    [
        f"the staging password is {VALUE}",
        f"Password: {VALUE}",
        f"**Password:** {VALUE}",
        f'password = "{VALUE}"',
        f"DB_PASSWORD={VALUE}",
        f"api_key: {VALUE}",
        f"the deploy token was `{VALUE}`",
        f"Connect with {DSN}",
        "https://" + "admin:" + VALUE + "@host.test/x",
        # The short forms, with a value beside them.
        f"pwd: {VALUE}",
        f"pass = {VALUE}",
        f"the staging pass is {VALUE}",
        f"run it with --pass={VALUE}",
        f"curl -H 'X-Api: bearer {VALUE}'",
        f"Bearer {VALUE}",
        f"auth: {VALUE}",
        f"basic_auth={VALUE}",
        # A table row: the word in one cell, four characters or more in a later one.
        f"| deploy token | {VALUE} | rotates monthly |",
        f"staging password | {VALUE} | ops",
    ],
)
def test_a_line_with_a_credential_value_is_a_credential_line(line: str) -> None:
    assert notes.credential_lines(f"first\n{line}\nlast") == {2}


@pytest.mark.parametrize(
    "line",
    [
        "the key point is to batch",
        "Rotate the token monthly.",
        "token budget for the map",
        "never commit a password",
        "see the secrets folder",
        "primary key (id, tenant)",
        "ssh://git@host.test/org/repo.git",
        "postgres://localhost:5432/app",
        "",
        # The short forms as ordinary words.
        "the tests pass on main",
        "pass --quiet to hide the banner",
        "pwd prints the folder you are in",
        "a bypass: never",
        "the auth flow uses cookies",
        "OAuth: enabled later",
        "it is sent as a bearer.",
        "the bearer of it",
        # Table rows with no value beside the word, and a row with no credential word at all.
        "| token |",
        "| token | ok |",
        "| token | ------ | :----: |",
        "grep -c token notes.md | sort",
        "| step | owner | what happens next |",
        "cut -d'|' -f2 file",
    ],
)
def test_a_credential_word_with_no_value_beside_it_is_not(line: str) -> None:
    assert notes.credential_lines(f"first\n{line}\nlast") == frozenset()


def test_a_key_block_is_a_credential_through_its_last_line() -> None:
    text = "\n".join(["intro", *BLOCK, "outro"])
    assert notes.credential_lines(text) == {2, 3, 4}
    unclosed = "\n".join(["intro", *BLOCK[:2], "more", "end of file"])
    assert notes.credential_lines(unclosed) == {2, 3, 4, 5}


def test_tokens_fold_case_accents_and_separators() -> None:
    assert notes.tokens("Café harness_core RADAR.py café") == [
        "cafe",
        "harness",
        "core",
        "radar",
        "py",
    ]


def test_policy_defaults_and_a_full_table() -> None:
    assert policy.validate_memory({}) == policy.MemoryPolicy()
    # Whoever says nothing gets the one default, which is one of the two answers the owner may give.
    assert policy.MemoryPolicy().project_readers == policy.DEFAULT_PROJECT_READERS
    assert policy.DEFAULT_PROJECT_READERS in (("any",), policy.KEEPERS)
    assert policy.validate_memory({"project_readers": ["any"]}).project_readers == (
        ("any",)
    )
    assert policy.validate_memory({"project_readers": []}).project_readers == ()
    full = policy.validate_memory(
        {
            "project_readers": ["claude", "codex", "claude"],
            "generated_map": True,
            "map_bytes": 8000,
            "retire_after_days": 30,
            "refresh_seconds": 0,
            "max_note_bytes": 1024,
            "dir": "~/notes",
        }
    )
    assert full == policy.MemoryPolicy(
        ("claude", "codex"), True, 8000, 30, 0, 1024, "~/notes"
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("readers", ["claude"]),
        ("project_readers", "claude"),
        ("project_readers", ["claude", "everyone"]),
        # A provider that no caller is ever taken for would lock everybody out.
        ("project_readers", ["copilot"]),
        ("generated_map", 1),
        ("map_bytes", 511),
        ("map_bytes", 20001),
        ("map_bytes", True),
        ("retire_after_days", 0),
        ("refresh_seconds", -1),
        ("max_note_bytes", "4MiB"),
        ("dir", "relative/notes"),
    ],
)
def test_policy_refuses_what_it_does_not_understand(key: str, value: Any) -> None:
    with pytest.raises(HarnessError) as caught:
        policy.validate_memory({key: value})
    assert caught.value.code == "workspace_policy_invalid"
    assert caught.value.detail["key"] == f"memory.{key}"


def test_readers_are_said_in_words() -> None:
    assert (
        policy.in_words(policy.KEEPERS) == "Claude sessions and a person at a terminal"
    )
    assert policy.in_words(("codex",)) == "Codex sessions"
    assert policy.in_words(()) == "nobody"
    assert all(policy.in_words((name,)) for name in policy.READERS)


def test_the_table_is_known_to_the_workspace_preflight(tmp_path: Path) -> None:
    file = tmp_path / ".harness.toml"
    file.write_text('[memory]\nproject_readers = ["claude"]\nmap_bytes = 4096\n')
    assert (
        workspace_policy.validate(tmp_path) == ""
    )  # a known table: no unknown-table warning
    file.write_text("[memory]\nmap_bytes = 1\n")
    with pytest.raises(HarnessError) as caught:
        workspace_policy.validate(tmp_path)
    assert caught.value.code == "workspace_policy_invalid"
    assert caught.value.detail["key"] == "memory.map_bytes"
    assert caught.value.detail["file"] == ".harness.toml"
    file.write_text("memory = 3\n")
    with pytest.raises(HarnessError):
        workspace_policy.validate(tmp_path)


def test_policy_is_read_from_the_workspace_file(tmp_path: Path) -> None:
    assert policy.load(tmp_path) == policy.MemoryPolicy()
    (tmp_path / ".harness.toml").write_text(
        '[memory]\nproject_readers = ["claude", "codex"]\nmap_bytes = 4096\n'
    )
    loaded = policy.load(tmp_path)
    assert loaded.project_readers == ("claude", "codex") and loaded.map_bytes == 4096
    (tmp_path / ".harness.toml").write_text("[memory]\nmap_bytes = 1\n")
    with pytest.raises(HarnessError):
        policy.load(tmp_path)


def test_the_rows_under_a_heading_that_names_a_credential_are_credential_lines() -> (
    None
):
    text = "\n".join(
        [
            "Where each service signs in:",  # 1
            "",  # 2
            "| Service | Token |",  # 3: the heading holds no value and stays
            "|---|---|",  # 4
            f"| billing | {VALUE} |",  # 5
            "| search | abc |",  # 6: under the heading, whatever its length
            "ledger | xyz",  # 7: still a row of that table
            "",  # 8: the table ends here
            "| after | the table |",  # 9
        ]
    )
    assert notes.credential_lines(text) == {5, 6, 7}
    # Without pipes at the edges, and with the word in the first column.
    loose = "\n".join(["Key | Used by", "--- | ---", "abc | billing", "next paragraph"])
    assert notes.credential_lines(loose) == {3}


def test_a_table_whose_heading_names_no_credential_stays() -> None:
    text = "\n".join(
        [
            "| Step | Owner |",
            "|---|---|",
            "| build | platform team |",
            "| the token step | ok |",  # a body row that says the word, with no value after it
            "",
            "A line with a | pipe and the word token, then a rule:",
            "---",
            "| not | a body row of anything |",
        ]
    )
    assert notes.credential_lines(text) == frozenset()
