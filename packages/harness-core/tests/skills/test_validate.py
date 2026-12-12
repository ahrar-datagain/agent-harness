"""Independent syntax, content and budget refusals, with clean releases for comparison."""

import hashlib
import secrets
import tomllib
from pathlib import Path

import pytest

from harness_core import leak, skills
from harness_core.errors import HarnessError


def verify(root: Path, rs: leak.Ruleset | None = None) -> skills.Manifest:
    return skills.validate(
        root,
        harness_version="1.0.0",
        ruleset=rs or leak.Ruleset.local(leak.Denylist.empty()),
    )


def pin(root: Path) -> bytes:
    data = skills.build_manifest(root, harness_version="1.0.0")
    (root / "skills/manifest.json").write_bytes(data)
    return data


def refuse(root: Path, code: str, rs: leak.Ruleset | None = None) -> HarnessError:
    pin(root)
    with pytest.raises(HarnessError) as failure:
        verify(root, rs)
    assert failure.value.code == code
    return failure.value


def test_shipped_release() -> None:
    root = Path(__file__).resolve().parents[4]
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    data = (root / "skills/manifest.json").read_bytes()
    assert data == skills.build_manifest(root, harness_version=version)
    manifest = skills.validate(
        root,
        harness_version=version,
        ruleset=leak.Ruleset.local(
            leak.Denylist.parse("example" + secrets.token_hex(8))
        ),
    )
    assert manifest.release_id == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize(
    "description",
    [
        ">",
        "|-",
        ">-",
        "|",
        "|+",
        ">+",
        "|2-",
        "plain: trap",
        "true",
        "~",
        "[]",
        "2026-01-01",
        "1.2",
        "&anchor data",
        "*alias",
        r'"bad\q"',
        "''",
        "text\ndescription: another",
        "hello # comment",
        "text\tvalue",
        '"open',
    ],
)
def test_bad_description(release: Path, description: str) -> None:
    (release / "skills/example/SKILL.md").write_text(
        f"---\nname: example\ndescription: {description}\n---\nBody\n"
    )
    refuse(release, "skill_frontmatter")


@pytest.mark.parametrize(
    "bad", ["\ufeff---", "----", "---\n---", "---\nname: extra", "---\n\tnested: bad"]
)
def test_delimiters(release: Path, bad: str) -> None:
    entry = release / "skills/example/SKILL.md"
    entry.write_text(entry.read_text().replace("---", bad, 1))
    refuse(release, "skill_frontmatter")


def test_name_and_quoted_colon(release: Path) -> None:
    entry = release / "skills/example/SKILL.md"
    entry.write_text(
        "---\r\nname: acme\r\ndescription: 'Use: it''s ready'\r\n---\r\nBody"
    )
    refuse(release, "skill_name_mismatch")
    entry.write_text(entry.read_text().replace("acme", "example"))
    pin(release)
    verify(release)


@pytest.mark.parametrize(
    "tool",
    [
        "`Read`",
        "Read tool",
        "Write(path)",
        "| Tool | Purpose |\n|---|---|\n| Agent | check |",
        "```\nEdit\n```",
        "MultiEdit",
        "NotebookEdit",
        "invoke_subagent",
        "apply_patch",
        "write_file",
        "delegate_task",
        "t3_thread_send",
        "mcp__t3-code__pull_request_create",
        "mcp__t3_code__other",
        "watch_pull_request",
        "exec_command",
        "functions.exec",
        "send_to_user",
        "device_open",
    ],
)
def test_tool_context_and_host_exception(release: Path, tool: str) -> None:
    refs = release / "skills/example/references"
    (refs / "hosts").mkdir()
    file = refs / "extra.md"
    file.write_text(tool)
    pin(release)
    assert any("skill_tool_reference" in note for note in verify(release).notes)
    file.rename(refs / "hosts/example.md")
    pin(release)
    verify(release)


@pytest.mark.parametrize(
    "link",
    [
        "[a](../../outside)",
        "[a](../%2E%2e/outside)",
        "[a](<../absent file.md>)",
        "![a](bad.png)",
        "[a][b]\n\n[b]: ../../outside",
        '[a](bad.md "title")',
        '<a href="../absent">text</a>',
        "[x](/absolute)",
        "[x](file:///outside)",
    ],
)
def test_links_in_references(release: Path, link: str) -> None:
    (release / "outside").touch()
    (release / "skills/example/references/note.md").write_text(link)
    refuse(release, "skill_link_invalid")


def test_valid_links_and_examples(release: Path) -> None:
    (release / "skills/example/references/note.md").write_text(
        "[here](#x) [entry](../SKILL.md#x) [external](https://example.com)\n"
        "`[not a link](absent)`\n~~~\n[x](bad)\n~~~\nRead the note. Write text.\n"
    )
    pin(release)
    verify(release)


@pytest.mark.parametrize(
    "where",
    ["references/note.md", "references/hosts/example.md", "extra.txt", "SKILL.md"],
)
@pytest.mark.parametrize("ci", [False, True])
def test_leak_fails_closed(release: Path, where: str, ci: bool) -> None:
    value = "acme" + secrets.token_hex(10)
    deny = leak.Denylist.parse(value)
    salt = leak.Salt(secrets.token_bytes(32))
    rs = (
        leak.Ruleset.ci(leak.SealedDenylist.parse(deny.seal(salt)), salt)
        if ci
        else leak.Ruleset.local(deny)
    )
    pin(release)
    verify(release, rs)
    file = release / "skills/example" / where
    file.parent.mkdir(exist_ok=True)
    file.write_text("[bad](../../" + value + ")")
    exc = refuse(release, "skill_leak", rs)
    assert value not in str(exc) + repr(exc)
    assert exc.__cause__ is None


@pytest.mark.parametrize(
    "what",
    [
        "version",
        "schema",
        "bytes",
        "sha256",
        "path",
        "duplicate",
        "extra",
        "missing",
        "changed",
        "unreadable",
    ],
)
def test_manifest_mismatch(release: Path, what: str) -> None:
    data = pin(release)
    verify(release)
    path = release / "skills/manifest.json"
    if what == "missing":
        path.unlink()
    elif what == "changed":
        (release / "skills/example/references/note.md").write_text("Different")
    elif what == "extra":
        (release / "skills/example/.hidden").touch()
    elif what == "duplicate":
        path.write_bytes(b'{"skills":{},' + data[1:])
    elif what == "unreadable":
        path.write_bytes(b"\xff")
    else:
        needle = {"schema": "agent-harness/skills/1", "version": "1.0.0"}.get(
            what, what
        ).encode()
        assert needle in data
        path.write_bytes(data.replace(needle, b"other", 1))
    with pytest.raises(HarnessError, match="skill_manifest"):
        verify(release)


def test_outside_symlink(release: Path) -> None:
    pin(release)
    (release / "skills/example/link").symlink_to(release.parent)
    with pytest.raises(HarnessError, match="skill_tree"):
        verify(release)


@pytest.mark.parametrize(
    ("field", "threshold"),
    [
        ("total_bytes", 65536),
        ("entry_bytes", 21504),
        ("resume_bytes", 9728),
        ("entry_lines", 400),
    ],
)
def test_budget_boundaries(release: Path, field: str, threshold: int) -> None:
    entry = release / "skills/example/SKILL.md"
    body = entry.read_bytes()
    ref = release / "skills/example/references/note.md"
    for n in (
        (4 * threshold - 1) // 5,
        (4 * threshold + 4) // 5,
        threshold - 1,
        threshold,
        threshold + 1,
    ):
        if field == "total_bytes":
            ref.write_bytes(b"x" * (n - len(body)))
        elif field == "entry_lines":
            entry.write_bytes(body + b"\n" * (n - body.count(b"\n")))
        else:
            entry.write_bytes(body + b"x" * (n - len(body)))
        pin(release)
        result = verify(release)
        assert (field in result.warnings) == (n >= threshold)
        expected = n >= threshold or (field == "entry_bytes" and n >= 9728)
        assert sum("skill_over_budget" in note for note in result.notes) == int(
            expected
        )


def test_product_rules_cannot_reduce_validation(release: Path) -> None:
    refuse(
        release,
        "skill_ruleset_invalid",
        leak.Ruleset.local(leak.Denylist.empty(), classes=leak.PRODUCT),
    )


def test_external_tool_data(release: Path) -> None:
    file = release / "skills/example/references/note.md"
    file.write_text("example_widget")
    pin(release)
    verify(release)
    result = skills.validate(
        release,
        harness_version="1.0.0",
        ruleset=leak.Ruleset.local(leak.Denylist.empty()),
        tool_names=("example_widget",),
    )
    assert any("skill_tool_reference" in note for note in result.notes)


def test_configured_budget(release: Path, tmp_path: Path) -> None:
    pin(release)
    verify(release)
    config = tmp_path / "budget.toml"
    config.write_text("entry_lines = 5\n")
    with pytest.raises(HarnessError, match="skill_over_budget"):
        skills.validate(
            release,
            harness_version="1.0.0",
            ruleset=leak.Ruleset.local(leak.Denylist.empty()),
            budgets=skills.Budgets.load(config),
        )
    for content in (
        "entry_lines = false",
        "extra = 6",
        "entry_lines = -1",
        "entry_bytes = 99999",
        "",
    ):
        config.write_text(content)
        with pytest.raises(HarnessError, match="skill_budget_invalid"):
            skills.Budgets.load(config)


@pytest.mark.parametrize(
    "link",
    [
        "[text][id]\n[id]: missing.md",
        "[a][]\n[a]: missing.md",
        r"[x](..\%2F..%2Fbad)",
        "[x](%2e%2e/%2e%2e/out)",
    ],
)
def test_reference_and_encoding(release: Path, link: str) -> None:
    (release / "skills/example/references/note.md").write_text(link)
    refuse(release, "skill_link_invalid")


def test_comments_references_and_escaped_paths(release: Path) -> None:
    refs = release / "skills/example/references"
    (refs / "a (1).md").touch()
    (refs / "note.md").write_text(
        "<!-- [x][absent] [z](outside) <img src='absent'> -->\n"
        "[go][LABEL]\n[label]: ../SKILL.md\n"
        r"[x](a%20\(1\).md)" + "\n"
    )
    pin(release)
    verify(release)


def test_absent_ruleset_list(release: Path) -> None:
    refuse(release, "skill_ruleset_invalid", leak.Ruleset.local())


@pytest.mark.parametrize("text", ["\ufeff---", "---\r", " ---", "---\t"])
def test_bad_delimiter(release: Path, text: str) -> None:
    path = release / "skills/example/SKILL.md"
    path.write_text(
        text + "\n" + path.read_text()[4:]
        if text != "---\r"
        else "---\rname: example\n---"
    )
    refuse(release, "skill_frontmatter")


def test_ruleset_presence() -> None:
    assert not leak.Ruleset.local().has_denylist
    local = leak.Denylist.empty()
    assert leak.Ruleset.local(local).has_denylist
    salt = leak.Salt(secrets.token_bytes(32))
    assert leak.Ruleset.ci(
        leak.SealedDenylist.parse(local.seal(salt)), salt
    ).has_denylist


@pytest.mark.parametrize(
    "value",
    [
        "use tools.Read",
        "functions.apply_patch",
        "functions.Read()",
        "https://example.com t3_thread_send",
        "Use the Bash tool",
        "Run the command via Bash",
        "Write using NotebookEdit",
        "mcp__t3-code__delegate_task",
    ],
)
def test_more_portability_contexts(release: Path, value: str) -> None:
    (release / "skills/example/references/note.md").write_text(value)
    pin(release)
    assert any("skill_tool_reference" in note for note in verify(release).notes)


@pytest.mark.parametrize("line", [b"\n", b"\r\n"])
def test_utf8_budget_counts_bytes(release: Path, line: bytes) -> None:
    path = release / "skills/example/SKILL.md"
    text = path.read_bytes().replace(b"\n", line)
    count, leftover = divmod(9728 - len(text), 2)
    path.write_bytes(text + "Ω".encode() * count + b"." * leftover)
    assert len(path.read_bytes()) == 9728
    pin(release)
    assert "resume_bytes" in verify(release).warnings


def test_lowered_entry_leg_warning(release: Path, tmp_path: Path) -> None:
    path = release / "skills/example/SKILL.md"
    body = path.read_bytes()
    for size in (799, 800, 999, 1000, 1001):
        path.write_bytes(body + b"x" * (size - len(body)))
        pin(release)
        config = tmp_path / "config"
        config.write_text("entry_bytes = 1000")
        limits = skills.Budgets.load(config)
        if size >= 1000:
            with pytest.raises(HarnessError, match="skill_over_budget"):
                limits.check(size, path.read_bytes())
        else:
            assert ("entry_bytes" in limits.check(size, path.read_bytes())) == (
                size >= 800
            )


@pytest.mark.parametrize(
    "item",
    [
        "[text][absent]",
        "[absent][]",
        "matrix[i][j]",
        "[LEVEL][TIMESTAMP]",
        "[docs](references/)",
        "[empty](./scripts)",
        "[home](./)",
        "[docs][d]\n[d]: references/",
    ],
)
def test_skill_directory_and_prose(release: Path, item: str) -> None:
    folder = release / "skills/example"
    (folder / "scripts").mkdir()
    file = folder / "SKILL.md"
    file.write_text(file.read_text() + "\n" + item + "\n")
    pin(release)
    assert not verify(release).notes
