"""The contributor commands operate on an ordinary checkout with a fresh home."""

import hashlib
import json
import secrets
import shutil
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

import harness_cli
from harness_core import paths, skills

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for variable in (
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "T3CODE_HOME",
        "GEMINI_CLI_HOME",
    ):
        monkeypatch.delenv(variable, raising=False)
    folder = tmp_path / "checkout"
    shutil.copytree(ROOT / "skills/centaur", folder / "skills/centaur")
    (folder / "skills/manifest.json").write_bytes(
        skills.build_manifest(folder, harness_version=version("harness-core"))
    )
    shutil.copyfile(ROOT / "pyproject.toml", folder / "pyproject.toml")
    (folder / "packages/harness-cli").mkdir(parents=True)
    (folder / "packages/harness-core").mkdir()
    monkeypatch.chdir(folder / "packages/harness-core")
    return folder


def run(*args: str) -> int:
    return harness_cli.main(["skills", *args])


def test_checkout_flow(checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = checkout / "skills"
    manifest = folder / "manifest.json"
    initial = json.loads(manifest.read_bytes())
    count = len(initial["skills"])
    assert run("validate") == 0
    out, err = capsys.readouterr()
    assert out.strip() == "ok: 1 skill"
    assert err.count("leak-denylist.txt") == 1 and "private names" in err.lower()
    assert str(checkout.parent) not in out + err
    assert run("validate", "--require-denylist") == 1
    assert "leak_denylist_missing" in capsys.readouterr().err
    description = 'Use for edits: handle "quoted" notes.'
    assert run("new", "release-notes", "--description", description) == 0
    entry = folder / "release-notes/SKILL.md"
    body = entry.read_text()
    assert json.loads(body.splitlines()[2].removeprefix("description: ")) == description
    assert all(word in body.lower() for word in ("when to use", "steps", "check"))
    out, _ = capsys.readouterr()
    assert "Added release-notes" in out and f"ok: {count + 1} skills" in out
    assert manifest.read_bytes() == skills.build_manifest(
        checkout, harness_version=initial["harness_version"]
    )
    before = manifest.stat()
    assert run("new", "release-notes", "--description", "Different") == 1
    assert entry.read_text() == body
    assert "already exists" in capsys.readouterr().err
    assert run("update") == 0
    assert "up to date" in capsys.readouterr().out
    assert manifest.stat().st_ino == before.st_ino
    assert manifest.stat().st_mtime_ns == before.st_mtime_ns
    entry.write_text(body + "\nMore\n")
    assert run("validate") == 1
    err = capsys.readouterr().err
    assert "skill_manifest_mismatch" in err and "uv run harness skills update" in err
    assert run("update") == 0
    assert "Changed release-notes" in capsys.readouterr().out
    shutil.rmtree(entry.parent)
    assert run("update") == 0
    assert "Removed release-notes" in capsys.readouterr().out
    assert json.loads(manifest.read_bytes()) == initial


@pytest.mark.parametrize(
    "name", ["../outside", "A Name", "test--name", "a" * 65, "synced"]
)
def test_name_refusals(
    checkout: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    assert run("new", name, "--description", "Create a report.") == 1
    err = capsys.readouterr().err
    assert "lowercase" in err and "hyphen" in err
    assert not (checkout / "skills" / name).exists()


def test_description_refusal(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("new", "example", "--description", "first\nsecond") == 1
    assert not (checkout / "skills/example").exists()
    assert "description" in capsys.readouterr().err
    assert run("new", "example") == 2
    err = capsys.readouterr().err
    assert "--description" in err and "uv run harness skills new" in err


def test_all_problems(checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    skill = checkout / "skills/example"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: acme\ndescription: Check\nlicense: custom\nallowed-tools: none\n---\n"
        "Use the Bash tool\n[broken](missing.md)\nCall functions.exec\n"
    )
    secret = "acme" + secrets.token_hex(12)
    deny = paths.resolve().leak_denylist
    deny.parent.mkdir(parents=True)
    deny.write_text(secret)
    (skill / "note.md").write_text("Text\n" + secret + "\n[broken](outside)\n")
    assert run("validate") == 1
    out, err = capsys.readouterr()
    assert "skill_manifest_mismatch" in err
    assert "skills/example/SKILL.md:2" in err and "skill_name_mismatch" in err
    assert "license" not in err
    assert (
        "SKILL.md:5 " in err
        and "allowed-tools" in err
        and "skill_automatic_action" in err
    )
    assert "note: skills/example/SKILL.md:7 " in err and "1 more" in err
    assert err.count("skill_tool_reference") == 1
    assert err.count("skill_link_invalid") == 1 and "skill_link_placeholder" in err
    assert "skills/example/note.md:2 " in err and "denylist:L1" in err
    assert "line 1 of the local list" in err and "harness leak" not in err
    assert secret not in out + err and str(checkout) not in out + err
    assert err.strip().endswith("problems")
    assert run("update") == 1
    out, err = capsys.readouterr()
    assert "Added example" in out and "skill_manifest_mismatch" not in err
    assert "[skill_tool_reference]" in err
    assert run("update") == 1
    assert "up to date" in capsys.readouterr().out


def test_builtin_and_path_privacy(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    token = "gh" + "p_" + secrets.token_hex(20)
    skill = checkout / "skills/example"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: example\ndescription: Check\n---\n" + token + "\n"
    )
    assert run("validate") == 1
    out, err = capsys.readouterr()
    assert "skills/example/SKILL.md:5 " in err and "token.github" in err
    assert "token.github.  Remove" in err
    assert token not in out + err
    deny = paths.resolve().leak_denylist
    deny.parent.mkdir(parents=True)
    private = "acme" + secrets.token_hex(12)
    deny.write_text(private)
    (skill / (private + ".md")).write_text("Use the Bash tool")
    assert run("update") == 1
    out, err = capsys.readouterr()
    assert private not in out + err and token not in out + err and "skill_leak" in err


def test_missing_entry_does_not_hide_others(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (checkout / "skills/empty").mkdir()
    (checkout / "skills/centaur/SKILL.md").write_text("no header\nUse the Bash tool")
    assert run("update") == 1
    err = capsys.readouterr().err
    assert "skills/empty/SKILL.md" in err
    assert "skills/centaur/SKILL.md:1" in err and "skill_frontmatter" in err
    assert "skill_tool_reference" not in err  # No manifest changes were written.
    assert run("validate") == 1
    err = capsys.readouterr().err
    assert "skills/centaur/SKILL.md:2" in err and "skill_tool_reference" in err
    assert "skills/empty/SKILL.md" in err and "skill_frontmatter" in err


@pytest.mark.parametrize("action", ["validate", "update", "new", "install"])
def test_outside_checkout(
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    monkeypatch.chdir(checkout.parent)
    extra = ["example", "--description", "Check"] if action == "new" else []
    assert run(action, *extra) == 1
    err = capsys.readouterr().err
    assert "--release-root" in err and "checkout" in err
    assert run(action, *extra, "--release-root", str(checkout)) == 0


def test_list_errors_stay_strict(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    deny = paths.resolve().leak_denylist
    deny.parent.mkdir(parents=True)
    deny.write_text("re:[")
    assert run("validate") == 1
    assert "leak_denylist_bad_regex" in capsys.readouterr().err
    deny.write_text("exampleplaceholderforvalidation")
    assert run("validate", "--require-denylist") == 0
    assert not capsys.readouterr().err


def test_no_agents(checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    home = checkout.parent
    before = set(home.iterdir())
    for opts in (["--dry-run"], []):
        assert run("install", *opts) == 0
        out, err = capsys.readouterr()
        assert "No agent" in out and "--home" in out and str(home) not in out + err
        assert set(home.iterdir()) == before


def test_install_discovery_and_repeat(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = checkout.parent
    (home / ".claude").mkdir()
    directory = home / ".claude/skills"
    assert run("install", "--dry-run") == 0
    out, err = capsys.readouterr()
    assert str(home) not in out + err
    assert "Claude Code" in out and "would install" in out and "centaur" in out
    assert not directory.exists() and not paths.resolve().skills_dir.exists()
    assert run("install") == 0
    out, err = capsys.readouterr()
    assert str(home) not in out + err
    link = directory / "centaur"
    assert "installed" in out and "already installed" not in out
    assert out.count("git pull") == 1 and "uv run harness skills install" in out
    assert link.is_symlink() and link.resolve() == checkout / "skills/centaur"
    identity = link.lstat().st_ino
    assert run("install") == 0
    assert "already installed" in capsys.readouterr().out
    assert run("new", "release-notes", "--description", "Check changes") == 0
    capsys.readouterr()
    assert run("install") == 0
    out, err = capsys.readouterr()
    assert str(home) not in out + err
    assert out.count("already installed") == 1 and "release-notes" in out
    assert link.lstat().st_ino == identity
    assert (directory / "release-notes").resolve() == checkout / "skills/release-notes"
    assert all(
        not (home / name).exists() for name in (".codex", ".agents", ".gemini", ".t3")
    )


def test_profiles_and_aliases(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = checkout.parent
    profile = home / ".t3/userdata/providers/antigravity"
    custom = home / "example"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
    for folder in (
        custom,
        home / ".claude",
        home / ".codex",
        home / ".gemini",
        profile / "first",
        profile / "second/config",
    ):
        folder.mkdir(parents=True)
    (profile / "extra").write_text("ignored")
    global_skills = home / ".gemini/config/skills"
    global_skills.mkdir(parents=True)
    (profile / "second/config/skills").symlink_to(global_skills)
    assert run("install") == 0
    out, err = capsys.readouterr()
    assert out.count("centaur") == 5 and out.count("git pull") == 1
    assert out.count("T3") == 2 and "Codex" in out and "Antigravity" in out
    assert str(home) not in out + err and "second" not in out + err
    for folder in (
        custom / "skills",
        home / ".agents/skills",
    ):
        link = folder / "centaur"
        assert link.is_symlink() and link.resolve() == checkout / "skills/centaur"
    for folder in (
        global_skills,
        profile / "first/config/skills",
        profile / "second/config/skills",
    ):
        entry = folder / "centaur"
        if sys.platform == "linux":
            # Antigravity read_file rejects symlinks whose realpath leaves config/skills/.
            assert not entry.is_symlink() and entry.is_dir()
            assert (entry / "SKILL.md").read_bytes() == (
                checkout / "skills/centaur/SKILL.md"
            ).read_bytes()
        else:
            assert entry.is_symlink() and entry.resolve() == checkout / "skills/centaur"
    assert not (home / ".claude/skills").exists()
    assert run("install") == 0
    assert capsys.readouterr().out.count("already installed") == 5


def test_explicit_and_foreign(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = checkout.parent
    (home / ".claude").mkdir()
    folder = home / "private"
    foreign = folder / "centaur"
    foreign.mkdir(parents=True)
    marker = foreign / "SKILL.md"
    marker.write_text("untouched")
    identity = foreign.stat().st_ino
    other = home / "another"
    options = ["--home", f"example={folder}", "--home", f"codex={other}"]
    for opts in (["--dry-run"], [], []):
        assert run("install", *options, *opts) == 3
        out, err = capsys.readouterr()
        assert "left alone" in out and "centaur" in out and "example" in out
        assert "skill_path_occupied" in out and str(home) not in out + err
        assert "your own older copy" in out and "move it outside" in out
        assert (
            "uv run harness skills install again" in out and "pick another name" in out
        )
        assert marker.read_text() == "untouched" and foreign.stat().st_ino == identity
        assert not (home / ".claude/skills").exists()
        assert (other / "centaur").is_symlink() == (not opts)


def test_invalid_before_install(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = checkout.parent / "elsewhere"
    for item in ("example", "=dir", "example=", f"{directory}=unused"):
        assert run("install", "--home", item) == 2
        err = capsys.readouterr().err
        assert "--home" in err and str(directory) not in err
    entry = checkout / "skills/centaur/SKILL.md"
    entry.write_text(entry.read_text() + "\nUse the Bash tool\n")
    for opts in (["--dry-run"], []):
        assert run("install", "--home", f"example={directory}", *opts) == 1
        err = capsys.readouterr().err
        assert "note:" not in err and "skill_manifest_mismatch" in err
        assert not directory.exists() and not paths.resolve().skills_dir.exists()


def test_install_refuses_overlapping_locations(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dest = checkout / "nested"
    assert run("install", "--home", f"example={dest}") == 1
    err = capsys.readouterr().err
    assert "skill_locations_invalid" in err and "--home" in err and str(dest) not in err
    assert not dest.exists()


def test_only_checkout_links_advance_in_place(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = checkout.parent / "custom"
    args = ("install", "--home", f"example={directory}")
    assert run(*args) == 0
    entry = checkout / "skills/centaur/SKILL.md"
    entry.write_text(entry.read_text() + "\nUpdated instructions.\n")
    assert run("update") == 0
    pin = hashlib.sha256((checkout / "skills/manifest.json").read_bytes()).hexdigest()
    ordinary = skills.check(
        checkout,
        [skills.Home("example", directory)],
        pin=pin,
        state_dir=paths.resolve().skills_dir,
        repair=True,
    )
    assert ordinary.rows[0].reason == "skill_generation_conflict"
    other = checkout.parent / "other"
    shutil.copytree(checkout / "skills", other / "skills")
    assert run(*args, "--release-root", str(other)) == 0
    assert (
        "now links to this checkout (it pointed to another one)"
        in capsys.readouterr().out
    )
    assert (directory / "centaur").resolve() == other / "skills/centaur"
    (directory / "centaur").unlink()
    assert run(*args) == 0
    assert (directory / "centaur").resolve() == entry.parent


@pytest.fixture
def second(checkout: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    assert run("new", "release-notes", "--description", "Summarize changes.") == 0
    capsys.readouterr()
    return checkout / "skills/release-notes"


@pytest.mark.parametrize(
    "leftover",
    [
        ".DS_Store",
        "release-notes/.DS_Store",
        "release-notes/.SKILL.md.swp",
        "Thumbs.db",
        "desktop.ini",
        "release-notes/SKILL.md~",
        "__pycache__/example.pyc",
        "release-notes/scripts/__pycache__/generated.md",
        "release-notes/example.pyc",
        "release-notes/example.pyo",
        "release-notes/example.pyd",
    ],
)
def test_checkout_leftovers(
    second: Path, leftover: str, capsys: pytest.CaptureFixture[str]
) -> None:
    base = second.parent
    path = base / leftover
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00Use the Bash tool\xff")
    manifest = base / "manifest.json"
    original = manifest.read_bytes()
    assert run("update") == 0
    assert "up to date" in capsys.readouterr().out
    assert manifest.read_bytes() == original
    assert run("validate") == 0
    assert run("new", "example", "--description", "Write a summary.") == 0
    assert path.name not in manifest.read_text()
    directory = base.parents[1] / "destination"
    args = ("install", "--home", f"example={directory}")
    assert run(*args, "--dry-run") == 0
    assert run(*args) == 0
    assert (directory / second.name).resolve() == second
    assert path.is_file()


def test_checkout_filter_does_not_change_release_policy(second: Path) -> None:
    root = second.parents[1]
    pin = hashlib.sha256((second.parent / "manifest.json").read_bytes()).hexdigest()
    directory = root.parent / "destination"
    (second / ".DS_Store").touch()
    report = skills.check(
        root,
        [skills.Home("example", directory)],
        pin=pin,
        state_dir=paths.resolve().skills_dir,
        repair=True,
    )
    assert report.issue == "skill_source_invalid" and not directory.exists()
    (second / "unlisted.md").touch()
    assert run("install", "--home", f"example={directory}") == 1
    assert not directory.exists()


@pytest.mark.parametrize(
    "filename", ["scripts/notes.py", "scripts/notes.sh", "notes.txt"]
)
def test_text_and_script_examples(
    second: Path, filename: str, capsys: pytest.CaptureFixture[str]
) -> None:
    file = second / filename
    file.parent.mkdir(exist_ok=True)
    file.write_text(
        "def read_file(): ...\ndef run_command(): ...\nclass Task: ...\n# [link](missing)\n"
        if file.suffix == ".py"
        else "read_file\n# [link](missing)\n"
    )
    assert run("update") == 0
    assert filename in (second.parent / "manifest.json").read_text()
    assert run("validate") == 0
    deny = paths.resolve().leak_denylist
    deny.parent.mkdir(parents=True)
    value = "acme" + secrets.token_hex(8)
    deny.write_text(value)
    token = "gh" + "p_" + secrets.token_hex(20)
    file.write_text(f"# {value}\n# {token}\n")
    assert run("update") == 1
    err = capsys.readouterr().err
    assert filename + ":1" in err and "denylist:L1" in err
    assert filename + ":2" in err and "token.github" in err
    assert value not in err and token not in err


@pytest.mark.parametrize("path", ["guide.md", "guide.MD", "guide.markdown"])
def test_instruction_checks_remain(
    second: Path, path: str, capsys: pytest.CaptureFixture[str]
) -> None:
    (second / path).write_text("Use the Bash tool\n[broken](missing.md)\n")
    assert run("update") == 1
    err = capsys.readouterr().err
    assert "skill_tool_reference" in err and "skill_link_invalid" in err


@pytest.mark.parametrize(
    ("path", "code", "explanation"),
    [
        ("release-notes/assets/logo.png", "skill_binary", "text files only"),
        ("README.md", "skill_loose_file", "Only skill folders"),
    ],
)
def test_unsupported_content(
    second: Path,
    capsys: pytest.CaptureFixture[str],
    path: str,
    code: str,
    explanation: str,
) -> None:
    item = second.parent / path
    item.parent.mkdir(exist_ok=True)
    item.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" if item.suffix == ".png" else b"read me"
    )
    for action in ("update", "validate", "install"):
        assert run(action) == 1
        err = capsys.readouterr().err
        assert err.count("skills/" + path) == 1 and f"[{code}]" in err
        assert (
            explanation in err
            and "leak-allow-binary" not in err
            and err.strip().endswith("1 problem")
        )


def test_advice_on_all_commands(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("new", "example", "--description", "Use the Bash tool") == 0
    out, err = capsys.readouterr()
    assert "skill_tool_reference" in err and out.strip().endswith("ok: 2 skills")
    file = checkout / "skills/example/SKILL.md"
    file.write_text(
        "---\nname: example\nlicense: custom\ndescription: >-\n  Use for notes.\n---\nCall functions.exec and send_to_user\nUse the Bash tool\n[Title](URL)\n"
        + "x\n" * 12000
    )
    folder = checkout.parent / "dest"
    for opts in (["update"], ["validate"], ["install", "--home", f"example={folder}"]):
        assert run(*opts) == 0
        out, err = capsys.readouterr()
        assert out.strip().endswith("ok: 2 skills")
        if opts[0] == "install":
            assert not err
            continue
        assert all(line.startswith("note: ") for line in err.splitlines())
        for code in (
            "skill_over_budget",
            "skill_link_placeholder",
            "skill_tool_reference",
        ):
            assert err.count(code) == 1
        assert "example/SKILL.md:7 " in err and "2 more" in err
        assert "example/SKILL.md:9 " in err and "backticks" in err
    assert (folder / "example").is_symlink()
    config = checkout.parent / "limits.toml"
    config.write_text("entry_lines = 400\n")
    assert run("validate", "--budget-config", str(config)) == 1
    err = capsys.readouterr().err
    assert any(
        "skill_over_budget" in line and not line.startswith("note:")
        for line in err.splitlines()
    )
    assert err.endswith("1 problem\n")


@pytest.mark.parametrize("field", ["hooks", "allowed-tools"])
def test_active_field_explained(
    second: Path, field: str, capsys: pytest.CaptureFixture[str]
) -> None:
    (second / "SKILL.md").write_text(
        f"---\nname: release-notes\ndescription: OK\n{field}:\n  - item\n---\n"
    )
    assert run("update") == 1
    err = capsys.readouterr().err
    assert (
        "SKILL.md:4 " in err
        and field in err
        and "without asking" in err
        and "Remove" in err
    )
    assert "skill_automatic_action" in err and err.endswith("1 problem\n")


def test_plain_description_comment(
    second: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (second / "SKILL.md").write_text(
        "---\nname: release-notes\ndescription: Read\n  this # first\n  please\n---\n"
    )
    assert run("update") == 1
    err = capsys.readouterr().err
    assert "SKILL.md:4 " in err and "Put the description in quotes" in err
    assert err.endswith("1 problem\n")


def test_description_positions_and_opaque_metadata(
    second: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (second / "SKILL.md").write_text(
        "---\nname: release-notes\nmetadata:\n  label: '[ignore](missing.md)'\ndescription: >-\n  Use this for summaries.\n  Use the Bash tool.\n---\nBody\n"
    )
    assert run("update") == 0
    err = capsys.readouterr().err
    assert (
        "SKILL.md:7 " in err
        and "skill_tool_reference" in err
        and "skill_link_invalid" not in err
    )


@pytest.mark.parametrize("relative", [".git", "vendor/.git"])
def test_nested_git(
    second: Path, capsys: pytest.CaptureFixture[str], relative: str
) -> None:
    history = second / relative
    objects = history / "objects"
    objects.mkdir(parents=True)
    for name in ("first", "second"):
        (objects / name).write_bytes(b"\x00\xfe")
    manifest = second.parent / "manifest.json"
    old = manifest.read_bytes()
    for command in ("update", "validate", "install"):
        assert run(command) == 1
        out, err = capsys.readouterr()
        assert err.count("skill_nested_git") == 1 and err.endswith("1 problem\n")
        assert "its own Git history" in err and "Remove .git from the copy" in err
        assert "objects" not in err + out and manifest.read_bytes() == old
    # Even unreadable skill content inside Git metadata must stay out of the scan.
    (objects / "link").symlink_to("missing")
    (second / "note.md").write_text("[broken](missing.md)\n")
    assert run("update") == 1
    err = capsys.readouterr().err
    assert "skill_link_invalid" in err and "skill_nested_git" in err
    assert err.endswith("2 problems\n")
    assert (objects / "first").read_bytes() == b"\x00\xfe"


def test_advice_scope(second: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = second / "SKILL.md"
    entry.write_text(entry.read_text() + "\nUse the Bash tool\n[Example](URL)\n")
    (second / "notes.md").write_text(
        "Call functions.exec\nUse the Bash tool\n[A](URL) [B](URL)\n"
    )
    assert run("update") == 0
    err = capsys.readouterr().err
    for code in ("skill_tool_reference", "skill_link_placeholder"):
        lines = [line for line in err.splitlines() if code in line]
        assert len(lines) == 1 and "release-notes/SKILL.md:" in lines[0]
        assert "2 more in this skill" in lines[0]
    assert run("update") == 0
    assert "note: skills/" not in capsys.readouterr().err
    assert run("new", "example", "--description", "Use the Bash tool") == 0
    err = capsys.readouterr().err
    assert "example/SKILL.md:3" in err and "release-notes" not in err
    assert run("validate") == 0
    err = capsys.readouterr().err
    assert (
        err.count("skill_tool_reference") == 2
        and err.count("skill_link_placeholder") == 1
    )
    (second / "notes.md").write_text("Use the Bash tool\n[broken](missing.md)")
    assert run("update") == 1
    err = capsys.readouterr().err
    assert "release-notes" in err and "skills/example/" not in err
    for cmd in ("update", "install"):
        assert run(cmd) == 1
        err = capsys.readouterr().err
        assert "note: skills/" not in err and "skill_link_invalid" in err


@pytest.mark.parametrize(("pad", "key"), [("   ", "metadata"), ("", "when to use")])
def test_imported_headers(
    second: Path, capsys: pytest.CaptureFixture[str], pad: str, key: str
) -> None:
    entry = second / "SKILL.md"
    entry.write_bytes(
        (
            f"---{pad}\r\nname: release-notes\r\n{key}: '[hidden](missing.md)'\r\n"
            f"description: Use the Bash tool\r\n---{pad}\r\nBody\r\n"
        ).encode()
    )
    assert run("update") == 0
    err = capsys.readouterr().err
    assert (
        "SKILL.md:4 " in err and "more" not in err and "skill_link_invalid" not in err
    )


def test_imported_bom(second: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = second / "SKILL.md"
    entry.write_bytes(b"\xef\xbb\xbf" + entry.read_bytes())
    assert run("update") == 1
    err = capsys.readouterr().err
    assert "SKILL.md:1 " in err and "byte order mark" in err
    assert (
        "UTF-8 without BOM" in err
        and "skill_frontmatter" in err
        and err.endswith("1 problem\n")
    )


def test_large_folder_note(second: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (second / "details.txt").write_text("detail\n" * 10000)
    assert run("update") == 0
    err = capsys.readouterr().err
    assert "This skill is large." in err and "Check that it needs every file." in err
    assert "time to load" not in err


@pytest.mark.parametrize("name", ["synced", "Upper", "a--b", "word.name", "a" * 65])
def test_imported_name(
    checkout: Path, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = checkout / "skills" / name
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Check this\n---\n"
    )
    for action in ("update", "validate", "install"):
        assert run(action) == 1
        err = capsys.readouterr().err
        assert "skill_name_invalid" in err and "reserved" in err


def test_manifest_temp(second: Path) -> None:
    temp = second.parent / ".manifest.json.0123456789abcdef.tmp"
    temp.write_bytes(b"{partial")
    assert run("validate") == 0 and temp.exists()
    assert run("install", "--dry-run") == 0 and temp.exists()
    assert run("update") == 0 and not temp.exists()
    for name in (".manifest.json.0123456789abcdeg.tmp", ".other.0123456789abcdef.tmp"):
        other = second.parent / name
        other.touch()
        assert run("update") == 1 and other.exists()
        other.unlink()


def test_linked_home_install(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = checkout.parent
    for name in ("home", "state"):
        actual = base / ("real-" + name)
        actual.mkdir()
        (base / name).symlink_to(actual)
    (base / "home/.claude").mkdir()
    monkeypatch.setenv("HOME", str(base / "home"))
    assert run("install", "--dry-run") == 0
    assert run("install") == 0
    assert (base / "home/.claude/skills/centaur").is_symlink()
    assert paths.resolve().home == base / "real-home"
    assert paths.resolve().state == base / "real-state/agent-harness"


def test_retired_skill_cli(second: Path, capsys: pytest.CaptureFixture[str]) -> None:
    directory = second.parents[2] / "destination"
    args = ("install", "--home", f"example={directory}")
    assert run(*args) == 0
    shutil.rmtree(second)
    assert run("update") == 0
    capsys.readouterr()
    link = directory / second.name
    assert run(*args, "--dry-run") == 0
    assert (
        "release-notes  would remove" in capsys.readouterr().out and link.is_symlink()
    )
    assert run(*args) == 0
    assert "release-notes  removed" in capsys.readouterr().out and not link.is_symlink()
    assert run(*args) == 0 and "release-notes" not in capsys.readouterr().out


def _receipt(link: Path) -> Path:
    return (
        paths.resolve().skills_dir
        / hashlib.sha256(bytes(link)).hexdigest()
        / "receipt.json"
    )


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize(
    "problem", ["truncated", "mode", "new_schema", "symlink", "deep", "invalid_target"]
)
def test_bad_receipt_is_local(
    second: Path, capsys: pytest.CaptureFixture[str], active: bool, problem: str
) -> None:
    directory = second.parents[2] / "destination"
    args = ("install", "--home", f"example={directory}")
    assert run(*args) == 0
    link = directory / second.name
    receipt = _receipt(link)
    if problem == "truncated":
        data = receipt.read_bytes()
        receipt.write_bytes(data[: len(data) // 2])
    elif problem == "mode":
        receipt.chmod(0o644)
    elif problem == "symlink":
        receipt.rename(receipt.with_suffix(".old"))
        receipt.symlink_to(receipt.with_suffix(".old"))
    elif problem == "deep":
        receipt.write_text("[" * 2000)
    else:
        obj = json.loads(receipt.read_bytes())
        if problem == "invalid_target":
            obj["target"] = "bad\x00target"
        else:
            obj["schema"] = "agent-harness/skill-ownership/2"
        receipt.write_text(json.dumps(obj))
    data = receipt.read_bytes()
    if not active:
        shutil.rmtree(second)
        assert run("update") == 0
    good = directory / "centaur"
    good.unlink()
    capsys.readouterr()
    for flags in (("--dry-run",), ()):
        assert run(*args, *flags) == (3 if active else 0)
        out, err = capsys.readouterr()
        assert "centaur  " in out and "could not finish" not in err
        assert good.is_symlink() == (not flags)
        assert receipt.read_bytes() == data and link.readlink() == second
        if active:
            assert (
                f"$XDG_STATE_HOME/agent-harness/skills/{receipt.parent.name}/receipt.json"
                in out
            )
            assert "delete that file" in out and "uv run harness skills install" in out
            assert (
                "skill_receipt_invalid" in out
                and str(directory.parent) not in out + err
            )
        else:
            assert second.name not in out
    if active:
        receipt.unlink()
        assert run(*args) == 0 and not receipt.exists()


def test_other_checkout_keeps_live_skill(
    second: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = second.parents[2] / "destination"
    args = ("install", "--home", f"example={directory}")
    assert run(*args) == 0
    link = directory / second.name
    receipt = _receipt(link)
    original = receipt.read_bytes()
    other = second.parents[2] / "other"
    shutil.copytree(second.parents[1], other)
    shutil.rmtree(other / "skills" / second.name)
    monkeypatch.chdir(other)
    assert run("update") == 0
    capsys.readouterr()
    for flags in (("--dry-run",), ()):
        assert run(*args, *flags) == 0
        out = capsys.readouterr().out
        assert "release-notes  left as it is. It comes from another checkout" in out
        assert receipt.read_bytes() == original and link.readlink() == second
    assert (directory / "centaur").readlink() == other / "skills/centaur"
    shutil.rmtree(second)
    assert run(*args, "--dry-run") == 0 and "would remove" in capsys.readouterr().out
    assert run(*args) == 0 and not link.is_symlink() and not receipt.exists()


@pytest.mark.parametrize("style", ["|", ">-"])
def test_multiline_source_location(
    second: Path, capsys: pytest.CaptureFixture[str], style: str
) -> None:
    (second / "SKILL.md").write_text(
        f"---\nname: release-notes\ndescription: {style}\n  Match \\d+.\n  [oops](missing.md) and use the Bash tool\n---\n"
    )
    assert run("update") == 1
    err = capsys.readouterr().err
    assert (
        err.count("SKILL.md:5 ") == 2
        and "skill_link_invalid" in err
        and "skill_tool_reference" in err
    )


def test_cut_description_advice(
    second: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = second / "SKILL.md"
    entry.write_text(
        "---\nname: release-notes\ndescription: Handle #12 with care\n---\n"
    )
    assert run("update") == 0
    err = capsys.readouterr().err
    assert "note: skills/release-notes/SKILL.md:3" in err
    assert (
        "description ends before the #" in err
        and "Put the description in quotes" in err
    )
    entry.write_text("---\nname: release-notes\ndescription: #12\n---\n")
    assert run("update") == 1 and "skill_frontmatter" in capsys.readouterr().err


def test_flow_action_blocked_on_all_paths(
    second: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (second / "SKILL.md").write_text(
        "---\nname: release-notes\ndescription: Check\nmetadata: [ 'a''[b' ]\nhooks: []\nallowed-tools: []\nnote: closing ]\n---\n"
    )
    for action in ("update", "validate", "install"):
        assert run(action) == 1
        err = capsys.readouterr().err
        assert err.count("skill_automatic_action") == 2 and err.endswith("2 problems\n")


@pytest.mark.parametrize(
    "value",
    [
        '"A\n  description" # [ignored](absent.md)',
        "A\n  description # [ignored](absent.md)",
    ],
)
def test_wrapped_description_ends_at_mark(
    second: Path, value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    (second / "SKILL.md").write_text(
        f"---\nname: release-notes\ndescription: {value}\n---\n"
    )
    assert run("update") == 0
    err = capsys.readouterr().err
    assert "skill_link_invalid" not in err
    assert ("skill_description_comment" in err) == (not value.startswith('"'))


@pytest.mark.parametrize(
    ("description", "problem"),
    [
        (r"<a href=\"SKILL.md\">self</a>", ""),
        (r"literal \\[notlink](bad.md)", ""),
        (r"[bad]\x28../outside.md\x29", "skill_link_invalid"),
        (r"Use \u0072ead_file here", "skill_tool_reference"),
    ],
)
def test_multiline_escaped_markdown(
    second: Path, description: str, problem: str, capsys: pytest.CaptureFixture[str]
) -> None:
    (second / "SKILL.md").write_text(
        '---\nname: release-notes\ndescription: "Line 1\n  ' + description + '"\n---\n'
    )
    assert run("update") == int(problem == "skill_link_invalid")
    err = capsys.readouterr().err
    if problem:
        assert problem in err and "SKILL.md:3 " in err
    else:
        assert "skill_link_invalid" not in err


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o777, 0o720, 0o500, 0o000])
def test_receipt_folder_permissions(
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: int,
) -> None:
    home = checkout.parent
    binary = home / "bin"
    binary.mkdir()
    monkeypatch.setenv("PATH", str(binary))
    for name in ("git", "claude"):
        path = binary / name
        path.write_text(
            '#!/bin/sh\nif [ "$1" = --version ]; then echo 2.1.346; fi\nexit 0\n'
        )
        path.chmod(0o700)
    agent = home / ".claude"
    agent.mkdir()
    assert run("new", "example", "--description", "Check an example.") == 0
    assert run("install") == 0
    capsys.readouterr()
    link = agent / "skills/centaur"
    folder = _receipt(link).parent
    original = _receipt(link).read_bytes()
    location = f"$XDG_STATE_HOME/agent-harness/skills/{folder.name}"
    safe = mode in (0o755, 0o750)
    try:
        for argv in (
            ["skills", "install", "--dry-run"],
            ["doctor"],
            ["skills", "install"],
            ["onboard"],
        ):
            folder.chmod(mode)
            assert harness_cli.main(argv) == (0 if safe else 3)
            out, err = capsys.readouterr()
            assert not err and str(home) not in out
            assert link.readlink() == checkout / "skills/centaur"
            if safe:
                assert location not in out
                if argv[0] == "onboard":
                    assert "No changes." in out and "No required steps." in out
                else:
                    assert "centaur" in out
            else:
                assert (
                    location in out
                    and "0700" in out
                    and "uv run harness skills install" in out
                )
                assert "receipt.json" not in out and "Delete" not in out
                if argv[0] != "skills":
                    assert "[you]" in out
            # Onboard runs the installer only if something needs repair.
            write = argv == ["skills", "install"]
            assert folder.stat().st_mode & 0o777 == (0o700 if safe and write else mode)
        (link.parent / "example").unlink()
        capsys.readouterr()
        assert harness_cli.main(["onboard"]) == (0 if safe else 3)
        assert (link.parent / "example").is_symlink()
        assert folder.stat().st_mode & 0o777 == (0o700 if safe else mode)
        assert (location in capsys.readouterr().out) == (not safe)
    finally:
        folder.chmod(0o700)
    assert _receipt(link).read_bytes() == original


@pytest.mark.parametrize(
    ("bad", "hint"),
    [
        (b"re:", "pattern"),
        (b"re:[", "regular expression"),
        (b"re:a*", "empty"),
        (b"!!!", "letters"),
        (b"a" * 65537, "65536"),
        (b"\xff", "UTF-8"),
    ],
    ids=["missing", "syntax", "empty", "punctuation", "long", "encoding"],
)
def test_private_list_error_location(
    checkout: Path, bad: bytes, hint: str, capsys: pytest.CaptureFixture[str]
) -> None:
    private = paths.resolve().leak_denylist
    private.parent.mkdir(parents=True)
    name = secrets.token_hex(16)
    private.write_bytes(name.encode() + b"\r\n# comment\r\n" + bad + b"\n")
    assert run("validate") == 1
    out, err = capsys.readouterr()
    assert "line 3" in err and hint in err
    assert name not in out + err and str(checkout.parent) not in out + err


@pytest.mark.parametrize(
    ("bad", "line"),
    [
        (b"# agent-harness leak-denylist.sealed v2 salt-id=invalid", 2),
        (b"invalid", 2),
        (
            b"# agent-harness leak-denylist.sealed v3 salt-id="
            + b"0" * 16
            + b" q=3 entries=1 regex-local-only=0",
            2,
        ),
    ],
)
def test_sealed_list_recovery(
    checkout: Path, bad: bytes, line: int, capsys: pytest.CaptureFixture[str]
) -> None:
    path = checkout.parent / "sealed"
    path.write_bytes(b"\n" + bad + b"\n")
    with path.open() as stream:
        assert (
            run(
                "validate",
                "--sealed-list",
                str(path),
                "--salt-fd",
                str(stream.fileno()),
            )
            == 1
        )
    out, err = capsys.readouterr()
    assert f"line {line}" in err and "sealed list" in err and "original" in err
    assert str(path) not in out + err and "salt-id=" not in out + err


def test_private_list_stars_and_strict_hint(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    private = paths.resolve().leak_denylist
    private.parent.mkdir(parents=True)
    private.write_text("# note\nac*me\n")
    assert run("validate") == 1
    err = capsys.readouterr().err
    assert "line 2" in err and "star" in err and "ac*me" not in err
    private.write_text("*acme*\n")
    (checkout / "skills/example").mkdir()
    (checkout / "skills/example/SKILL.md").write_text(
        "---\nname: example\ndescription: Check\n---\npreacmecorp\n"
    )
    assert run("validate") == 1
    err = capsys.readouterr().err
    assert "denylist:L1" in err and r"re:\bname\b" in err and "preacmecorp" not in err
