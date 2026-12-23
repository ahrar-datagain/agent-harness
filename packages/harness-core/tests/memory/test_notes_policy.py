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


def read(text: str, file: str = "file-stem.md") -> notes.Note:
    return notes.read(text, file=file).note


def test_nested_and_top_level_type_are_both_read_and_nested_wins() -> None:
    nested = read(NESTED)
    assert (nested.name, nested.type) == ("build-cache", "feedback")
    # A strict YAML parser rejects this description (a second colon); the line reader keeps it whole.
    assert (
        nested.description
        == "Keep the build cache outside the checkout: it survives a clean"
    )
    assert nested.heading == "Build cache" and nested.body.startswith("# Build cache")
    top = read('---\nname: "quoted name"\ntype: Reference\n---\nbody')
    assert (top.name, top.type, top.body) == ("quoted name", "reference", "body")
    both = read("---\nname: n\ntype: project\nmetadata:\n  type: user\n---\n")
    assert both.type == "user"


@pytest.mark.parametrize(
    "text",
    [
        "# Only a heading\n\nBody text.",
        "---\nname: never closed\ntype: project\n\n# Only a heading\n\nBody text.",
    ],
)
def test_a_note_without_a_closed_frontmatter_block_is_still_a_note(text: str) -> None:
    note = read(text)
    assert (note.name, note.type) == ("file-stem", notes.UNKNOWN)
    assert note.description == "Only a heading" and "Body text." in note.body


def test_a_description_falls_back_and_odd_text_is_tolerated() -> None:
    assert read("\ufeffFirst line of text.\r\nSecond.").description == (
        "First line of text."
    )
    crlf = read("---\r\nname: win\r\nmetadata:\r\n  type: project\r\n---\r\nBody")
    assert (crlf.name, crlf.type, crlf.body) == ("win", "project", "Body")
    assert read("---\nname: n\ntype: sticky\n---\n").type == "unknown"
    assert read(
        "---\nname:\ndescription: ''\n---\n\ntext\n# Heading\n"
    ).description == ("Heading")
    assert read("") == notes.Note("file-stem", "", "unknown", "", "")
    # Half a character, a line end and a colour in quotes: what is shown is one line that can be printed.
    odd = read('---\nname: "a\\ud800b"\ndescription: "one\\ntwo \\u001b[31mred"\n---\n')
    assert (odd.name, odd.description) == ("a b", "one two  [31mred")


def test_links_and_named_files() -> None:
    assert notes.links_in(NESTED) == {"release-steps", "gate-notes.md"}
    assert notes.cites(NESTED) == (("packages/core/cache.py", "src/old/cache.py"), 2)
    text = (
        "[[a|label]] [[b#part]] [x](<c d.md>) https://example.test/docs/page.html "
        "`settings.toml` ./tools/run.sh ~/notes/todo.txt and/or"
    )
    assert notes.cites(text)[0] == ("tools/run.sh", "~/notes/todo.txt", "settings.toml")
    many = " ".join(f"src/mod{i}/file.py" for i in range(notes.MAX_CITES + 9))
    some, total = notes.cites(many)
    assert (len(some), total) == (notes.MAX_CITES, notes.MAX_CITES + 9)


CODE = "48" + "15"
WORD = "violet" + "leaf"


@pytest.mark.parametrize(
    ("text", "name", "description", "hidden"),
    [
        # What an escape in quotes hides from its line.
        (f'---\nname: n\ndescription: "PIN:\\t{CODE}"\n---\n', "n", 3, 1),
        (
            f'---\nname: "PIN:\\t{CODE}"\ndescription: fine\n---\n',
            "file-stem",
            "fine",
            1,
        ),
        # Two harmless lines that say it side by side.
        (f"---\nname: the PIN\ndescription: {CODE}\n---\n", "the PIN", 3, 1),
        # A key that is there twice: the second one never takes the place of the first.
        (
            f'---\nname: "pwd: {WORD}"\nname: "PIN:\\t{CODE}"\ndescription: fine\n---\n',
            "file-stem",
            "fine",
            1,
        ),
        (
            f"---\nname: n\ndescription: pwd is {WORD}7\ndescription: the {CODE} one\n---\n",
            "n",
            3,
            1,
        ),
        # Nor does a later heading, or the next line of the text.
        (f"# pwd: {WORD}\n\n# The {CODE} plan\n", "file-stem", 1, 1),
        (f"pwd: {WORD}\nand then {CODE}\n", "file-stem", 1, 1),
    ],
)
def test_nothing_takes_the_place_of_what_is_not_shown(
    text: str, name: str, description: str | int, hidden: int
) -> None:
    found = notes.read(text, file="file-stem.md")
    if isinstance(description, int):
        description = notes.NOT_SHOWN.format(line=description, file="file-stem.md")
    note = found.note
    assert (note.name, note.description, found.hidden) == (name, description, hidden)
    assert WORD not in repr(note) and note.heading == ""
    assert not notes.credential_lines(f"{note.name}: {note.description}")


def test_a_line_that_is_a_credential_is_blank_in_what_is_searched() -> None:
    # Put together here, so that this file itself holds no line shaped like a credential.
    value = "Xk29vQmB" + "7tLp4Zs"
    dsn = "postgres://" + "svc_reader:" + value + "@db.internal.test:5432/app"
    text = "\n".join(
        [
            "---",
            "name: db-access",
            f"description: Connect with {dsn}",
            "metadata:",
            "  type: reference",
            f"  supersedes: OBSOLETE pwd {value}",
            "---",
            "",
            f"The dump in ops/dumps/app.sql came through {dsn}",
            "Rotate the token monthly, see ops/rotate.sh.",
            *BLOCK,
            "After the block: restart the pooler.",
        ]
    )
    found = notes.read(text, file="db-access.md")
    assert found.note.body == (
        "Rotate the token monthly, see ops/rotate.sh.\n\n\n\nAfter the block: restart the pooler."
    )
    assert found.hidden == len(notes.credential_lines(text)) and found.hidden >= 5
    assert found.note.type == "reference" and value not in repr(found.note)
    assert notes.cites(found.note.body) == (("ops/rotate.sh",), 1)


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
            "old_after_days": 30,
            "max_note_bytes": 1024,
        }
    )
    assert full == policy.MemoryPolicy(("claude", "codex"), 30, 1024)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("readers", ["claude"]),
        ("project_readers", "claude"),
        ("project_readers", ["claude", "everyone"]),
        # A provider that no caller is ever taken for would lock everybody out.
        ("project_readers", ["copilot"]),
        ("old_after_days", True),
        ("generated_map", True),
        ("retire_after_days", 30),
        ("old_after_days", 0),
        ("refresh_seconds", -1),
        ("max_note_bytes", "4MiB"),
        ("dir", "~/notes"),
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
    file.write_text('[memory]\nproject_readers = ["claude"]\nold_after_days = 60\n')
    assert (
        workspace_policy.validate(tmp_path) == ""
    )  # a known table: no unknown-table warning
    file.write_text("[memory]\nold_after_days = 0\n")
    with pytest.raises(HarnessError) as caught:
        workspace_policy.validate(tmp_path)
    assert caught.value.code == "workspace_policy_invalid"
    assert caught.value.detail["key"] == "memory.old_after_days"
    assert caught.value.detail["file"] == ".harness.toml"
    file.write_text("memory = 3\n")
    with pytest.raises(HarnessError):
        workspace_policy.validate(tmp_path)


def test_policy_is_read_from_the_workspace_file(tmp_path: Path) -> None:
    assert policy.load(tmp_path) == policy.MemoryPolicy()
    (tmp_path / ".harness.toml").write_text(
        '[memory]\nproject_readers = ["claude", "codex"]\nold_after_days = 90\n'
    )
    loaded = policy.load(tmp_path)
    assert loaded.project_readers == ("claude", "codex") and loaded.old_after_days == 90
    (tmp_path / ".harness.toml").write_text("[memory]\nold_after_days = 0\n")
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
