"""Public commands, isolated from the user's executables, home and agent state."""

import json
import os
import shutil
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths, skills

ROOT = Path(__file__).resolve().parents[3]
GIT = shutil.which("git")
EMAIL = "acme" + "@" + "example.com"


def test_setup_prompt() -> None:
    prompt = (ROOT / "docs/setup-prompt.txt").read_text()
    assert len(prompt) < 2100
    commands = [
        "git --version",
        "2.54.0",
        "brew install git",
        "ppa:git-core/ppa",
        "git clone PASTE_URL_HERE",
        "command -v uv",
        "curl -LsSf https://astral.sh/uv/install.sh | sh",
        "~/.local/bin/uv",
        "uv sync --frozen",
        "uv run harness onboard",
        "uv run harness doctor",
    ]
    positions = [prompt.index(command) for command in commands]
    assert positions == sorted(positions)
    for word in ("password", "key", "code", "credential", "ask", "wait"):
        assert word in prompt.lower()


def program(bin_dir: Path, name: str, script: str) -> None:
    binary = bin_dir / name
    binary.write_text("#!/bin/sh\n" + script + "\n")
    binary.chmod(0o700)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "home"
    bin_dir = base / "bin"
    bin_dir.mkdir(parents=True)
    for key in os.environ.copy():
        if key.startswith(("XDG_", "GIT_")) or key in (
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
            "T3CODE_HOME",
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(base))
    monkeypatch.setenv("PATH", str(bin_dir))
    program(
        bin_dir,
        "git",
        'test "$GIT_OPTIONAL_LOCKS" = 0 && test "$GIT_NO_LAZY_FETCH" = 1 || exit 2',
    )
    root = tmp_path / "checkout"
    (root / "packages/harness-cli").mkdir(parents=True)
    (root / "packages/harness-core").mkdir()
    (root / "pyproject.toml").touch()
    (root / "skills/example").mkdir(parents=True)
    (root / "skills/example/SKILL.md").write_text(
        "---\nname: example\ndescription: Check an example.\n---\n# Example\n"
    )
    (root / "skills/manifest.json").write_bytes(
        skills.build_manifest(root, harness_version=version("harness-core"))
    )
    monkeypatch.chdir(root)
    return base


def agent(home: Path, binary: str, status: int = 0) -> None:
    folder, output, command = {
        "claude": (".claude", "2.1.346 (Claude Code)", "auth status"),
        "codex": (".codex", "codex-cli 0.177.3", "login status"),
        "agy": (".gemini", "1.5.22", "never"),
        "antigravity": (".gemini", "1.5.22", "never"),
        "t3": (".t3", "0.1.16", "never"),
    }[binary]
    (home / folder).mkdir(exist_ok=True)
    program(
        home / "bin",
        binary,
        f"""case "$*" in
        --version) echo '{output}' ;;
        *'{command}') echo '{EMAIL}'; echo '{EMAIL}' >&2; exit {status} ;;
        *) echo "$*" > "$HOME/unexpected"; exit 2 ;;
        esac""",
    )


def report(
    capsys: pytest.CaptureFixture[str], command: str, expected: int
) -> dict[str, Any]:
    code = harness_cli.main([command, "--json"])
    out, err = capsys.readouterr()
    assert code == expected, (out, err)
    assert not err and EMAIL not in out and str(Path.home()) not in out
    assert not (Path.home() / "unexpected").exists()
    data = json.loads(out)
    assert set(data) == {"schema", "command", "checks", "changes", "exit_code"}
    assert (data["schema"], data["command"], data["exit_code"]) == (
        1,
        command,
        expected,
    )
    assert {row["section"] for row in data["checks"]} == {
        "checkout",
        "agents",
        "skills",
        "t3",
        *(["regular"] if command == "doctor" else []),
    }
    for row in data["checks"]:
        assert set(row) == {"section", "code", "state", "message", "next", "note"}
        assert row["message"] and row["code"] and isinstance(row["note"], bool)
        assert row["state"] in ("ok", "fix", "you", "unknown")
        assert bool(row["next"]) == (row["state"] != "ok")
    return data


def check(data: dict[str, Any], code: str) -> dict[str, Any]:
    return next(row for row in data["checks"] if row["code"] == code)


def snapshot(base: Path) -> dict[Path, tuple[int, int]]:
    # Only which commands are used is written down at every one of them.
    found = (p for p in base.rglob("*") if "called" not in p.parts)
    return {p: (p.lstat().st_ino, p.lstat().st_mtime_ns) for p in found}


def test_empty_home(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = snapshot(home.parent)
    for command in ("doctor", "onboard"):
        data = report(capsys, command, 3)
        assert not data["changes"]
        assert check(data, "agents.none")["state"] == "you"
        assert check(data, "t3.missing")["note"]
        assert check(data, "checkout.private_names")["note"]
        assert snapshot(home.parent) == before


@pytest.mark.parametrize(
    ("binary", "folder"),
    [
        ("claude", ".claude/skills"),
        ("codex", ".agents/skills"),
        ("agy", ".gemini/config/skills"),
        ("antigravity", ".gemini/config/skills"),
    ],
)
def test_one_agent(
    home: Path, capsys: pytest.CaptureFixture[str], binary: str, folder: str
) -> None:
    agent(home, binary)
    before = snapshot(home.parent)
    first = report(capsys, "doctor", 3)
    assert snapshot(home.parent) == before
    assert check(first, "skills.link")["state"] == "fix"
    assert "uv run harness onboard" in check(first, "skills.link")["next"]
    done = report(capsys, "onboard", 0)
    assert len(done["changes"]) == 1
    assert check(done, "skills.link")["state"] == "ok"
    target = home / folder / "example"
    assert (
        "immediately live" in check(done, "skills.link")["message"]
    ) == target.is_symlink()
    if sys.platform == "linux" and binary in ("agy", "antigravity"):
        assert not target.is_symlink() and target.is_dir()
        assert (target / "SKILL.md").read_bytes() == (
            Path.cwd() / "skills/example/SKILL.md"
        ).read_bytes()
    else:
        assert target.is_symlink() and target.resolve() == Path.cwd() / "skills/example"
    before = snapshot(home.parent)
    assert not report(capsys, "onboard", 0)["changes"]
    assert snapshot(home.parent) == before
    identifier = "antigravity" if binary == "agy" else binary
    login = check(report(capsys, "doctor", 0), identifier + ".sign_in")
    if identifier == "antigravity":
        assert login["state"] == "unknown" and login["note"]
        assert "Settings → Providers" in login["next"]
    else:
        assert login["state"] == "ok"
    assert harness_cli.main(["onboard"]) == 0
    out, err = capsys.readouterr()
    assert "No changes" in out and EMAIL not in out + err


@pytest.mark.parametrize("binary", ["claude", "codex"])
@pytest.mark.parametrize(("status", "state"), [(1, "you"), (2, "unknown")])
def test_sign_in(
    home: Path, capsys: pytest.CaptureFixture[str], binary: str, status: int, state: str
) -> None:
    agent(home, binary, status)
    data = report(capsys, "onboard", 3)
    assert data["changes"]
    row = check(data, binary + ".sign_in")
    assert row["state"] == state and not row["note"]
    assert "sign in" in row["next"].lower()
    assert harness_cli.main(["doctor"]) == 3
    out, err = capsys.readouterr()
    assert EMAIL not in out + err and not err
    if binary == "codex":
        assert "signed out" not in out.lower()


def test_profiles_and_conflict(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for binary in ("claude", "codex", "agy", "t3"):
        agent(home, binary)
    profiles = home / ".t3/userdata/providers/antigravity"
    for profile in ("example-profile", "acme-profile"):
        (profiles / profile).mkdir(parents=True)
    foreign = home / ".claude/skills/example"
    foreign.mkdir(parents=True)
    marker = foreign / "keep"
    marker.write_text("unchanged")
    data = report(capsys, "onboard", 3)
    assert "profile" not in json.dumps(data)
    assert len(data["changes"]) == 4
    for folder in profiles.iterdir():
        entry = folder / "config/skills/example"
        if sys.platform == "linux":
            assert not entry.is_symlink() and entry.is_dir()
            assert (entry / "SKILL.md").read_bytes() == (
                Path.cwd() / "skills/example/SKILL.md"
            ).read_bytes()
        else:
            assert entry.is_symlink()
    assert marker.read_text() == "unchanged" and not foreign.is_symlink()
    assert check(data, "skills.link")["state"] == "you"
    assert "left alone" in check(data, "skills.link")["message"].lower()
    assert "0.1.16" in check(data, "t3.version")["message"]
    assert not report(capsys, "onboard", 3)["changes"]


def test_bad_skill_blocks_writes(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    Path("skills/example/SKILL.md").write_text("no header")
    before = snapshot(home.parent)
    data = report(capsys, "onboard", 3)
    failure = check(data, "checkout.validation")
    assert "example" in failure["message"] and "header" in failure["message"].lower()
    assert "uv run harness skills validate" in failure["next"]
    assert not data["changes"] and snapshot(home.parent) == before


def test_denylist(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    agent(home, "codex")
    private = paths.resolve().leak_denylist
    private.parent.mkdir(parents=True)
    private.write_text("example\n")
    data = report(capsys, "onboard", 3)
    assert not data["changes"] and "example" not in json.dumps(data)
    assert "checkout.private_names" not in json.dumps(data)


def test_usage(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for command in ("doctor", "onboard"):
        assert harness_cli.main([command, "--help"]) == 0
        assert "--json" in capsys.readouterr().out
        for arg in ("--js", EMAIL):
            assert harness_cli.main([command, arg]) == 2
            assert EMAIL not in capsys.readouterr().err


def test_unopened_agent_and_bad_version(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    (home / ".claude").rmdir()
    data = report(capsys, "onboard", 3)
    assert check(data, "claude.setup")["state"] == "you"
    assert not (home / ".claude").exists()
    (home / ".claude").mkdir()
    program(home / "bin", "claude", f"echo '{EMAIL}'")
    data = report(capsys, "onboard", 3)
    assert check(data, "claude.version")["state"] == "unknown"


def test_failed_check(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    agent(home, "claude")
    private = paths.resolve().leak_denylist
    private.parent.mkdir(parents=True)
    private.write_text("re:[")
    data = report(capsys, "onboard", 1)
    assert not data["changes"]
    # What is kept could hold a private name, so it is said that nobody has looked.
    for code in ("checkout.validation", "skills.kept"):
        assert check(data, code)["state"] == "unknown"


def test_timeout_kills_descendant(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    monkeypatch.setattr("harness_cli.probes.TIMEOUT", 0.3)
    agent(home, "codex")
    program(
        home / "bin",
        "codex",
        """
    if [ "$1" = --version ]; then echo 0.177.3; exit 0; fi
    (/bin/sleep 1; echo alive > "$HOME/escaped") &
    echo started > "$HOME/started"
    wait
    """,
    )
    data = report(capsys, "doctor", 3)
    login = check(data, "codex.sign_in")
    assert login["state"] == "unknown" and "timed out" in login["message"]
    assert (home / "started").exists()
    time.sleep(1.1)
    assert not (home / "escaped").exists()


def test_dirty_and_behind(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    agent(home, "claude")
    program(
        home / "bin",
        "git",
        f"""
    [ "$GIT_OPTIONAL_LOCKS" = 0 ] && [ "$GIT_NO_LAZY_FETCH" = 1 ] || exit 2
    case "$*" in
      *status*) echo '?? {EMAIL}' ;;
      *merge-base*refs/remotes/origin/main*HEAD*) exit 1 ;;
      *) echo "$*" > "$HOME/unexpected"; exit 2 ;;
    esac
    """,
    )
    data = report(capsys, "onboard", 0)
    assert check(data, "checkout.dirty")["note"]
    behind = check(data, "checkout.behind")
    assert behind["note"] and "git pull" in behind["next"]


def test_unreadable_profiles(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    agent(home, "claude")
    profiles = home / ".t3/userdata/providers/antigravity"
    profiles.mkdir(parents=True)
    original = Path.iterdir

    def folders(path: Path):
        if path == profiles:
            raise PermissionError(EMAIL)
        return original(path)

    monkeypatch.setattr(Path, "iterdir", folders)
    data = report(capsys, "onboard", 1)
    assert not data["changes"] and check(data, "skills.discovery")["state"] == "unknown"


def test_failed_repair_and_retry(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    agent(home, "claude")
    agent(home, "codex")
    from harness_core.skills import install, ownership

    original = install.install

    def write(dest: ownership.Destination, *args: Any, **kwargs: Any) -> Path | None:
        if ".claude" in dest.path.parts:
            raise PermissionError(EMAIL)
        return original(dest, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(install, "install", write)
        data = report(capsys, "onboard", 3)
    assert len(data["changes"]) == 1 and "Codex" in data["changes"][0]
    blocked = [
        c for c in data["checks"] if c["section"] == "skills" and c["state"] != "ok"
    ]
    assert len(blocked) == 1 and "permissions" in blocked[0]["next"]
    assert "skill_io_error" in blocked[0]["message"]
    done = report(capsys, "onboard", 0)
    assert len(done["changes"]) == 1 and "Claude Code" in done["changes"][0]


def test_empty_checkout_and_missing_history(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    agent(home, "codex")
    (home / "bin/git").unlink()
    data = report(capsys, "onboard", 0)
    assert check(data, "checkout.history")["state"] == "unknown"
    monkeypatch.chdir(home)
    data = report(capsys, "doctor", 3)
    assert check(data, "checkout.missing")["state"] == "you"


def test_changed_inventory_and_all_links(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "codex")
    report(capsys, "onboard", 0)
    Path("skills/acme").mkdir()
    Path("skills/acme/SKILL.md").write_text(
        "---\nname: acme\ndescription: Check.\n---\n# Check\n"
    )
    data = report(capsys, "onboard", 3)
    assert "skills/acme" in check(data, "checkout.validation")["message"]
    assert harness_cli.main(["skills", "update"]) == 0
    capsys.readouterr()
    done = report(capsys, "onboard", 0)
    assert len(done["changes"]) == 1 and "acme" in done["changes"][0]
    assert len([c for c in done["checks"] if c["code"] == "skills.link"]) == 2
    (home / ".agents/skills/example").unlink()
    assert len(report(capsys, "onboard", 0)["changes"]) == 1


def test_status_discards_both_streams(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess
    from unittest.mock import patch

    agent(home, "codex")
    agent(home, "claude")
    with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as launch:
        report(capsys, "doctor", 3)
    seen: set[str] = set()
    for call in launch.call_args_list:
        args = call.args[0]
        if args[-1] == "status":
            seen.add(args[0])
            assert call.kwargs["stdout"] == call.kwargs["stderr"] == subprocess.DEVNULL
            assert call.kwargs["start_new_session"]
    assert seen == {"codex", "claude"}


@pytest.mark.parametrize("error", [PermissionError, ProcessLookupError])
def test_finished_group(
    home: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    from harness_cli import probes

    def finished(group: int, sig: int) -> None:
        raise error

    monkeypatch.setattr(os, "killpg", finished)
    assert probes.run("git", "status").status == 0


def test_local_git(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_cli import probes

    assert GIT
    (home / "bin/git").unlink()
    (home / "bin/git").symlink_to(GIT)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    agent(home, "claude")

    def git(*args: str) -> None:
        assert (
            probes.run(
                "git", "-c", "user.name=example", "-c", f"user.email={EMAIL}", *args
            ).status
            == 0
        )

    git("init", "--quiet")
    git(
        "add", "--", "pyproject.toml", "skills/example/SKILL.md", "skills/manifest.json"
    )
    git("commit", "-qm", "example")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    before = snapshot(home.parent)
    clean = report(capsys, "doctor", 3)
    assert check(clean, "checkout.current")["state"] == "ok"
    assert check(clean, "checkout.status")["state"] == "ok"
    assert snapshot(home.parent) == before

    git("commit", "--allow-empty", "-qm", "acme")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("update-ref", "HEAD", "HEAD^")
    Path("pyproject.toml").write_text("# local changes\n")
    before = snapshot(home.parent)
    dirty = report(capsys, "doctor", 3)
    assert (
        check(dirty, "checkout.dirty")["note"]
        and check(dirty, "checkout.behind")["note"]
    )
    assert snapshot(home.parent) == before


def test_t3_managed_antigravity_only(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".t3/userdata/providers/antigravity/example").mkdir(parents=True)
    data = report(capsys, "onboard", 0)
    assert data["changes"] and check(data, "antigravity.t3")["state"] == "ok"
    assert "agents.none" not in json.dumps(data)
    assert check(data, "antigravity.sign_in")["state"] == "unknown"
    assert check(report(capsys, "doctor", 0), "skills.link")["state"] == "ok"
    assert not report(capsys, "onboard", 0)["changes"]


@pytest.mark.parametrize("count", [1, 1000])
def test_one_probe_per_command_not_profile(
    home: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    from harness_cli import probes

    for binary in ("claude", "codex", "agy", "t3"):
        agent(home, binary)
    calls: list[tuple[str, ...]] = []

    def record(*args: str, **kwargs: Any) -> probes.Result:
        calls.append(args)
        return probes.Result(0, b"1.0.0")

    monkeypatch.setattr(probes, "run", record)
    homes = [skills.Home(f"T3 Antigravity {n}", home / str(n)) for n in range(count)]
    list(probes.git_checks(Path.cwd()))
    list(probes.agent_checks(homes, home))
    probes.t3_check()
    assert len(calls) == len(set(calls)) == 8


def test_recheck_wins_over_the_installer_result(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subsequent change is visible, even if a link was successfully made."""
    agent(home, "claude")
    original = skills.check
    calls: list[bool] = []

    def competing_edit(*args: Any, **kwargs: Any) -> skills.Report:
        report = original(*args, **kwargs)
        calls.append(kwargs["repair"])
        if kwargs["repair"]:
            link = home / ".claude/skills/example"
            link.unlink()
            link.mkdir()
        return report

    monkeypatch.setattr(skills, "check", competing_edit)
    data = report(capsys, "onboard", 3)
    assert calls == [False, True, False]
    assert len(data["changes"]) == 1
    assert check(data, "skills.link")["state"] == "you"
    assert (home / ".claude/skills/example").is_dir()


def test_source_changed_during_install(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    agent(home, "claude")
    original = skills.check

    def stale(*args: Any, **kwargs: Any) -> skills.Report:
        if kwargs["repair"]:
            Path("skills/example/SKILL.md").write_text("unfinished")
        return original(*args, **kwargs)

    monkeypatch.setattr(skills, "check", stale)
    data = report(capsys, "onboard", 1)
    assert not data["changes"] and not (home / ".claude/skills/example").exists()
    assert "example" in check(data, "checkout.validation")["message"]
    assert check(data, "skills.failed")["state"] == "unknown"


def test_missing_t3_is_optional_once(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for command in ("doctor", "onboard"):
        assert harness_cli.main([command]) == 3
        output = capsys.readouterr().out
        line = next(line for line in output.splitlines() if "T3 Code command" in line)
        assert line.lower().count("optional") == 1


def test_shared_refusal(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    agent(home, "claude")
    original = home / ".claude/skills/example"
    original.mkdir(parents=True)
    assert harness_cli.main(["skills", "install"]) == 3
    installed = capsys.readouterr().out
    assert "your own older copy" in installed and "move it outside" in installed
    for command in ("doctor", "onboard"):
        item = check(report(capsys, command, 3), "skills.link")
        assert item["state"] == "you"
        assert f"{item['message']} {item['next']}" in installed
    assert original.is_dir() and not original.is_symlink()


def writing_agents(home: Path) -> None:
    program(
        home / "bin",
        "claude",
        """
        case "$*" in
        --version) echo '2.1.346 (Claude Code)' ;;
        'auth status')
            dir=${CLAUDE_CONFIG_DIR:-"$HOME/.claude"}
            /bin/mkdir -p "$dir/backups"
            : > "$dir/backups/example"
            : > "$HOME/.claude.json"
            exit 1 ;;
        *) exit 2 ;;
        esac
    """,
    )
    program(
        home / "bin",
        "codex",
        """
        dir=${CODEX_HOME:-"$HOME/.codex"}
        /bin/mkdir -p "$dir/tmp/arg0"
        case "$*" in
        --version) echo 'codex-cli 0.177.3' ;;
        *'login status') exit 1 ;;
        *) exit 2 ;;
        esac
    """,
    )


@pytest.mark.parametrize("first", ["doctor", "onboard"])
def test_unopened_agents_stay_unopened(
    home: Path, capsys: pytest.CaptureFixture[str], first: str
) -> None:
    writing_agents(home)
    before = snapshot(home.parent)
    for command in (first, "onboard" if first == "doctor" else "doctor"):
        data = report(capsys, command, 3)
        assert snapshot(home.parent) == before
        assert data == report(capsys, command, 3)
        assert snapshot(home.parent) == before
        assert not data["changes"] and check(data, "skills.no_home")["state"] == "you"
        for key in ("claude", "codex"):
            assert check(data, key + ".version")["state"] == "ok"
            assert check(data, key + ".setup")["state"] == "you"
            assert key + ".sign_in" not in json.dumps(data)


def test_codex_shared_skills_are_not_a_login_home(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    writing_agents(home)
    (home / ".agents/skills").mkdir(parents=True)
    data = report(capsys, "doctor", 3)
    assert not (home / ".codex").exists()
    assert check(data, "codex.setup")["state"] == "you"


@pytest.mark.parametrize("variable", ["CLAUDE_CONFIG_DIR", "CODEX_HOME"])
def test_relative_override(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
) -> None:
    writing_agents(home)
    root = Path.cwd()
    monkeypatch.setenv(variable, "example-relative")
    monkeypatch.chdir(home)
    (home / "example-relative").mkdir()
    before = snapshot(home)
    assert harness_cli.main(["skills", "install", "--release-root", str(root)]) == 1
    out, err = capsys.readouterr()
    assert (
        variable in err and "full path" in err and "example-relative" not in out + err
    )
    monkeypatch.chdir(root)
    for command in ("doctor", "onboard"):
        data = report(capsys, command, 1)
        message = json.dumps(data)
        assert (
            message.count(variable) == 1
            and "full path" in message
            and "example-relative" not in message
        )
    assert snapshot(home) == before


def test_tilde_override(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    writing_agents(home)
    (home / "acme").mkdir()
    (home / "example").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "~/acme")
    monkeypatch.setenv("CODEX_HOME", "~/example")
    data = report(capsys, "onboard", 3)
    for key in ("claude", "codex"):
        assert check(data, key + ".sign_in")["state"] == "you"
    assert (home / "acme/skills/example").is_symlink()
    assert (home / ".agents/skills/example").is_symlink()
    assert (home / "example/tmp/arg0").is_dir()
    assert not Path("~").exists()


def preview_action(home: Path, capsys: pytest.CaptureFixture[str], phrase: str) -> None:
    before = snapshot(home.parent)
    data = report(capsys, "doctor", 3)
    fixes = [item for item in data["checks"] if item["state"] == "fix"]
    assert len(fixes) == 1 and phrase in fixes[0]["message"]
    assert "uv run harness onboard" in fixes[0]["next"]
    assert harness_cli.main(["skills", "install", "--dry-run"]) == 0
    assert fixes[0]["message"].rstrip(".") in capsys.readouterr().out
    assert snapshot(home.parent) == before


@pytest.mark.parametrize("changed", [False, True])
def test_checkout_switch(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    changed: bool,
) -> None:
    agent(home, "claude")
    report(capsys, "onboard", 0)
    link = home / ".claude/skills/example"
    root = Path.cwd()
    monkeypatch.chdir(home)
    moved = root.rename(home.parent / "moved")
    monkeypatch.chdir(moved)
    if changed:
        link.unlink()
        (moved / "skills/example/note.md").write_text("New file.")
        assert harness_cli.main(["skills", "update"]) == 0
        capsys.readouterr()
    preview_action(home, capsys, "would link to this checkout")
    done = report(capsys, "onboard", 0)
    assert len(done["changes"]) == 1
    assert (
        "now links to this checkout (it pointed to another one)" in done["changes"][0]
    )
    assert link.readlink() == moved / "skills/example"
    assert not report(capsys, "onboard", 0)["changes"]


@pytest.mark.parametrize("kind", ["linked", "foreign", "private"])
def test_retired_link(
    home: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    agent(home, "codex")
    assert harness_cli.main(["skills", "new", "acme", "--description", "Check."]) == 0
    capsys.readouterr()
    report(capsys, "onboard", 0)
    link = home / ".agents/skills/acme"
    shutil.rmtree("skills/acme")
    assert harness_cli.main(["skills", "update"]) == 0
    capsys.readouterr()
    if kind == "foreign":
        link.unlink()
        link.write_text("unchanged")
        data = report(capsys, "onboard", 3)
        assert not data["changes"] and link.read_text() == "unchanged"
        assert any(
            "acme" in c["message"] and c["state"] == "you" for c in data["checks"]
        )
        return
    if kind == "private":
        denylist = paths.resolve().leak_denylist
        denylist.parent.mkdir(parents=True)
        denylist.write_text("acme\n")
    preview_action(home, capsys, "would remove the old link and its record")
    done = report(capsys, "onboard", 0)
    assert (
        len(done["changes"]) == 1
        and "removed the old link and its record" in done["changes"][0]
    )
    assert ("acme" in json.dumps(done)) == (kind != "private")
    assert not link.is_symlink() and (home / ".agents/skills/example").is_symlink()
    assert not report(capsys, "onboard", 0)["changes"]


def test_interrupted_link(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.skills import ownership

    agent(home, "claude")
    save = ownership.Destination.save

    def stop_after_publish(
        dest: ownership.Destination, record: ownership.Receipt | None
    ) -> None:
        if record and not record.pending:
            raise OSError
        save(dest, record)

    with monkeypatch.context() as patch:
        patch.setattr(ownership.Destination, "save", stop_after_publish)
        report(capsys, "onboard", 3)
    assert (home / ".claude/skills/example").is_symlink()
    preview_action(home, capsys, "would finish an interrupted installation")
    done = report(capsys, "onboard", 0)
    assert (
        len(done["changes"]) == 1
        and "finished an interrupted installation" in done["changes"][0]
    )
    assert not report(capsys, "onboard", 0)["changes"]


def test_other_checkout_kept(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    agent(home, "claude")
    root = Path.cwd()
    other = shutil.copytree(root, home.parent / "other")
    monkeypatch.chdir(other)
    assert harness_cli.main(["skills", "new", "acme", "--description", "Check."]) == 0
    capsys.readouterr()
    report(capsys, "onboard", 0)
    monkeypatch.chdir(root)
    link = home / ".claude/skills/acme"
    before = snapshot(home.parent)
    preview = report(capsys, "doctor", 3)
    kept = next(c for c in preview["checks"] if "acme" in c["message"])
    assert kept["state"] == "ok" and "from another checkout" in kept["message"]
    assert harness_cli.main(["skills", "install", "--dry-run"]) == 0
    assert kept["message"] in capsys.readouterr().out
    assert snapshot(home.parent) == before
    done = report(capsys, "onboard", 0)
    assert len(done["changes"]) == 1 and "example" in done["changes"][0]
    assert kept in done["checks"] and link.readlink() == other / "skills/acme"
    assert snapshot(home.parent)[link] == before[link]
    before = snapshot(home.parent)
    assert not report(capsys, "onboard", 0)["changes"]
    for command in ("doctor", "onboard"):
        assert harness_cli.main([command]) == 0
        out = capsys.readouterr().out
        assert out.count(kept["message"]) == 1 and f"[ok] {kept['message']}" in out
    assert snapshot(home.parent) == before


@pytest.mark.parametrize("layout", ["default", "custom", "unrelated"])
def test_damaged_receipt(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
) -> None:
    if layout == "custom":
        monkeypatch.setenv("XDG_STATE_HOME", str(home.parent / "state"))
    agent(home, "claude")
    report(capsys, "onboard", 0)
    (receipt,) = paths.resolve().skills_dir.glob("*/receipt.json")
    receipt.write_text("{")
    if layout == "unrelated":
        shutil.rmtree(home / ".claude")
        (home / "bin/claude").unlink()
    agent(home, "codex")
    before = snapshot(home.parent)
    preview = report(capsys, "doctor", 3)
    assert snapshot(home.parent) == before
    expected = 0 if layout == "unrelated" else 3
    done = report(capsys, "onboard", expected)
    assert len(done["changes"]) == 1 and "Codex" in done["changes"][0]
    assert (home / ".agents/skills/example").is_symlink()
    assert not report(capsys, "onboard", expected)["changes"]
    assert receipt.read_text() == "{"
    if layout == "unrelated":
        assert "receipt.json" not in json.dumps([preview, done])
        return
    failed = check(preview, "skills.link")
    assert failed["state"] == "you" and not failed["note"]
    assert failed in done["checks"] and "Claude Code" in failed["message"]
    location = (
        f"$XDG_STATE_HOME/{receipt.relative_to(home.parent / 'state')}"
        if layout == "custom"
        else f"~/{receipt.relative_to(home)}"
    )
    advice = f"{failed['message']} {failed['next']}"
    assert location in advice and "delete" in advice.lower() and "install" in advice
    assert harness_cli.main(["skills", "install", "--dry-run"]) == 3
    assert advice in capsys.readouterr().out
    assert harness_cli.main(["onboard"]) == 3
    assert advice in capsys.readouterr().out


def test_protection_note(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from importlib import util

    agent(home, "claude")
    original = util.find_spec

    def available(name: str, package: str | None = None) -> object:
        return object() if name == "harness_cli.leak" else original(name, package)

    monkeypatch.setattr(util, "find_spec", available)
    for command, code in (("doctor", 3), ("onboard", 0)):
        data = report(capsys, command, code)
        note = check(data, "checkout.protect")
        assert (
            note["note"] and json.dumps(data).count("docs/protect-a-repository.md") == 1
        )
        assert "harness leak protect" not in json.dumps(note)
