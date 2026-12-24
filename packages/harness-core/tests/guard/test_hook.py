"""Exercise the actual POSIX shell and isolated interpreter without running the input."""

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from harness_core.guard import Refusal, decision, hook, launcher


def shell(script: str, command: str, folder: Path) -> str:
    data = json.dumps(
        {
            "tool_name": "Bash",
            "hook_event_name": "PreToolUse",
            "tool_input": {"command": command},
            "cwd": str(folder),
        },
        indent=2,
    )
    result = subprocess.run(
        ["/bin/sh", "-c", script],
        input=data,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0 and not result.stderr
    return result.stdout


def stub(folder: Path) -> Path:
    tool = folder / "git"
    tool.write_text("""#!/bin/sh
echo call >> "$PATH/calls"
case "$*" in
*rev-parse*) printf '/acme\\n/acme/.git\\n/acme/.git\\n';;
*status*) printf ' M a file\\000';;
esac
""")
    tool.chmod(0o700)
    return tool


def test_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "acme 'space"
    folder.mkdir()
    stub(folder)
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.chdir(folder)
    state = folder / "state"
    state.mkdir()
    script = launcher.command(state)
    broken = script.replace(shlex.quote(sys.executable), "/missing")
    for cmd in ("ls", "git status", "git diff", "git log", "git show HEAD"):
        assert not shell(broken, cmd, folder)
    assert not list(state.iterdir())
    assert not shell(script, "git commit -m x -- a", folder)
    assert not Path("calls").exists()
    assert not shell(broken, "git add -A", folder)
    assert (state / "fault").is_dir()
    (state / "fault").rmdir()
    assert not shell(
        script.replace("from guard.hook", "from missing.hook"), "git add -A", folder
    )
    assert (state / "fault").is_dir()


def test_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    stub(tmp_path)
    # A real directory is needed for status and the common-dir identity.
    # This fixture uses the existing non-temporary system directory only as an identity.
    tool = tmp_path / "git"
    tool.write_text(
        tool.read_text().replace("/acme/.git", "/usr/bin").replace("/acme", "/usr")
    )
    script = launcher.command(tmp_path)
    out = shell(script, "cd . && git add -A", tmp_path)
    reply = json.loads(out)["hookSpecificOutput"]
    assert reply["permissionDecision"] == "deny"
    assert "git commit -m" in reply["permissionDecisionReason"]
    assert "Changed here ('a file')." in reply["permissionDecisionReason"]
    assert not shell(script, "echo 'git reset --hard'", tmp_path)
    assert not shell(script, "git add -u -- a", tmp_path)
    assert not (tmp_path / "fault").exists()
    for binary in ("GIT", "Git", "/usr/bin/gIt"):
        assert shell(script, f"{binary} add .", tmp_path) == out
        assert not shell(script, f"{binary} add -- a", tmp_path)


def test_missing_state_on_startup_failure(tmp_path: Path) -> None:
    state = tmp_path / "missing" / "guard"
    script = launcher.command(state).replace(shlex.quote(sys.executable), "/missing")
    assert not shell(script, "git status", tmp_path)
    assert not state.exists()
    assert not shell(script, "git add .", tmp_path)
    assert (state / "fault").is_dir()
    assert (state / "fault").stat().st_mode & 0o077 == 0


def test_advice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def status(path: Path, *args: str) -> bytes:
        assert "status" in args
        return b"?? a file\0"

    monkeypatch.setattr(hook, "git", status)
    hit = Refusal("commit", tmp_path, tmp_path, tmp_path)
    assert "git add -- <your files>" in hook.advice(hit)
    (tmp_path / "MERGE_HEAD").touch()
    assert "git commit -m" not in hook.advice(hit)
    assert "git add -- <your files>" in hook.advice(hit)
    assert "git archive HEAD" in hook.advice(hit._replace(rule="stash"))


def test_failure_modes(tmp_path: Path) -> None:
    script = launcher.command(tmp_path)
    for payload in ("{git add .", '{"tool_input":{"new":"git add ."}}'):
        result = subprocess.run(
            ["/bin/sh", "-c", script],
            input=payload,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert not result.stdout + result.stderr and result.returncode == 0
        (tmp_path / "fault").rmdir()


def test_all_advice_is_harmless_when_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unchanged(hit: Refusal) -> str:
        return ""

    monkeypatch.setattr(hook, "_changes", unchanged)
    commands: set[str] = set()
    for rule in decision.RULES:
        hit = Refusal(rule, tmp_path, tmp_path, tmp_path)
        messages = [hook.advice(hit), hook.advice(hit._replace(substitution=True))]
        if rule == "restore":
            messages.append(hook.advice(hit._replace(staged=True)))
        if rule in ("add", "commit"):
            merge = tmp_path / "MERGE_HEAD"
            merge.touch()
            messages.append(hook.advice(hit))
            merge.unlink()
        for message in messages:
            examples = re.findall(r"\bgit .*?(?= and | before | first |$)", message)
            assert examples and len(examples) == message.count("git ")
            commands.update(examples)
    # Parse only. No example is ever executed, even if an edit makes it runnable.
    runnable = {
        cmd
        for cmd in commands
        if subprocess.run(
            ["/bin/sh", "-n", "-c", cmd], capture_output=True, timeout=5
        ).returncode
        == 0
    }
    assert runnable == {"git diff HEAD", "git diff --cached", "git clean -nd"}
    assert "git push origin HEAD:refs/heads/<your-branch>" in commands


def test_substitution_advice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core.guard import decide, decision

    def normal(_: Path) -> bool:
        return False

    monkeypatch.setattr(decision, "temporary", normal)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=5)
    hit = decide('git commit -m "fix: stop using `git stash`"', tmp_path)
    assert hit and "single quotes" in hook.advice(hit)


@pytest.mark.parametrize("rule", ["add", "commit", "restore", "checkout", "reset"])
@pytest.mark.parametrize("alone", [True, False])
def test_copying_advice_never_selects_someone_elses_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule: str, alone: bool
) -> None:
    def status(path: Path, *args: str) -> bytes:
        return b" M colleague.py\0" + (b"" if alone else b" M mine.py\0")

    monkeypatch.setattr(hook, "git", status)
    colleague = tmp_path / "colleague.py"
    colleague.write_text("untouched")
    # Simulate the effect of a copied command on a named path, without invoking Git.
    tool = tmp_path / "git"
    tool.write_text(
        '#!/bin/sh\nfor arg do if [ "$arg" = colleague.py ]; then echo selected > colleague.py; fi; done\n'
    )
    tool.chmod(0o700)
    text = hook.advice(Refusal(rule, tmp_path, tmp_path, tmp_path))
    start = "git commit -m" if rule in ("add", "commit") else "git restore"
    command = text[text.index(start) :]
    subprocess.run(
        ["/bin/sh", "-c", command],
        cwd=tmp_path,
        env={"PATH": str(tmp_path), "HOME": str(tmp_path)},
        capture_output=True,
        timeout=5,
    )
    assert colleague.read_text() == "untouched"
    assert "colleague.py" in text and "colleague.py" not in command
    assert "mine.py" not in command and "<your file" in command


@pytest.mark.parametrize("prepend", [False, True])
@pytest.mark.parametrize("spelling", ["direct", "trailing", "link"])
def test_stdlib_precedes_guard(prepend: bool, spelling: str, tmp_path: Path) -> None:
    core = Path(launcher.__file__).resolve().parents[1]
    if spelling == "link":
        link = tmp_path / "linked"
        link.symlink_to(core, target_is_directory=True)
        core = link
    root = str(core) + ("/" if spelling == "trailing" else "")
    start = launcher.START.removesuffix("run()")
    if prepend:
        start = start.replace("sys.path.append(", "sys.path.insert(0, ")
    # Exercise the registered bootstrap and its historical search order.
    # No sibling may remain discoverable or have supplied an import during startup.
    probe = (
        "import sys; before = sys.path.copy(); "
        + start
        + """
assert sys.path == before, sys.path
assert run.__module__ == "guard.hook"
assert "guard" not in sys.stdlib_module_names
for name, module in sys.modules.copy().items():
    if (getattr(module, "__file__", None) or "").startswith(sys.argv[1].rstrip("/") + "/"):
        assert name == "guard" or name.startswith("guard."), name
"""
    )
    subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", probe, root],
        check=True,
        timeout=10,
    )


def test_registered_text_is_stable() -> None:
    core = str(Path(launcher.__file__).resolve().parents[1])
    raw = launcher.command(Path("/example/state"))
    pinned = raw.replace(shlex.quote(sys.executable), "python").replace(
        shlex.quote(core), "/example/core"
    )
    assert (
        pinned
        == r"""# agent-harness-guard-v1
raw=$(/bin/cat 2>/dev/null) || exit 0
case "$raw" in *[gG][iI][tT]*) ;; *) exit 0 ;; esac
case "$raw" in *add*|*commit*|*reset*|*checkout*|*restore*|*clean*|*stash*|*push*|*switch*) ;; *) exit 0 ;; esac
if reply=$(printf '%s' "$raw" | python -I -S -B -c 'import sys; sys.path.append(sys.argv[1]); from guard.hook import run; run()' /example/core /example/state 2>/dev/null); then
    [ -z "$reply" ] || printf '%s\n' "$reply"
else
    [ -d /example/state/fault ] || (umask 077; /bin/mkdir -p /example/state/fault) 2>/dev/null || :
fi
exit 0"""
    )


@pytest.mark.parametrize(
    "command",
    [
        "git add '",
        "git add \\",
        "git add $(echo",
        "git add . <<EOF",
        "git add .; git -C",
    ],
)
def test_unreadable_line_is_not_a_broken_guard(tmp_path: Path, command: str) -> None:
    assert not shell(launcher.command(tmp_path), command, tmp_path)
    assert not (tmp_path / "fault").exists()
