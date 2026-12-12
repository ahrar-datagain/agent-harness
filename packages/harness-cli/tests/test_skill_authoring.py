"""The contributor commands operate on an ordinary checkout with a fresh home."""

import json
import secrets
import shutil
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
    assert out.strip().endswith(f"ok: {count} skills")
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
    assert "skill_manifest_mismatch" in capsys.readouterr().err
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
    assert "--description" in capsys.readouterr().err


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
    for line, field in [(4, "license"), (5, "allowed-tools")]:
        assert any(
            f"SKILL.md:{line} " in msg and field in msg and "portable" in msg
            for msg in err.splitlines()
        )
    for line in (7, 9):
        assert any(
            f"SKILL.md:{line} " in msg and "skill_tool_reference" in msg
            for msg in err.splitlines()
        )
    assert err.count("skill_link_invalid") == 2
    assert "skills/example/note.md:2 " in err and "denylist:L1" in err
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
    assert "skills/centaur/SKILL.md:2" in err and "skill_frontmatter" in err


@pytest.mark.parametrize("action", ["validate", "update", "new"])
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
