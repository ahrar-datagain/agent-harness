"""Black-box checks in disposable Git repositories. No network or global config."""

import errno
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

TERM = "acme & example"
PRIVATE_ADDRESS = ".".join(("192", "168", "10", "8"))


def key(n: int = 1) -> str:
    return "gh" + "p_" + ("abcXYZ12" + str(n)) * 4


class Repo:
    def __init__(self, base: Path) -> None:
        self.home = base / "home"
        self.home.mkdir()
        (self.home / "empty").mkdir()
        self.root = base / "an example"
        self.root.mkdir()
        self.env = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TEMPLATE_DIR": str(self.home / "empty"),
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
        }
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Example")
        self.git("config", "user.email", "example" + "@example.com")

    def call(
        self, args: Sequence[str], *, ok: int | None = 0, data: bytes = b""
    ) -> tuple[int, str]:
        with subprocess.Popen(
            args,
            cwd=self.root,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        ) as p:
            try:
                out, _ = p.communicate(data, timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.communicate()
                raise
            text = out.decode(errors="replace")
            if ok is not None:
                assert p.returncode == ok, text
            return p.returncode, text

    def git(self, *args: str, ok: int | None = 0) -> str:
        return self.call(["git", *args], ok=ok)[1].strip()

    def cli(self, *args: str, ok: int = 0, data: bytes = b"") -> str:
        return self.call(
            [sys.executable, "-m", "harness_cli", "leak", *args], ok=ok, data=data
        )[1]

    def names(self, entries: str = TERM) -> Path:
        f = self.home / ".config/agent-harness/leak-denylist.txt"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(entries + "\n")
        return f

    def add(self, path: str, content: str) -> None:
        (self.root / path).write_text(content)
        self.git("add", "--", path)

    def commit(self, message: str = "example") -> None:
        self.git("commit", "-qm", message)

    def publish(self, there: Path, *refs: str) -> None:
        """Bring these to a remote, as a push would do it."""
        self.git("init", "--bare", "-q", str(there))
        self.git(f"--git-dir={there}", "fetch", "-q", str(self.root), *refs)

    def native(self) -> bool:
        return (
            self.call(
                [
                    "git",
                    "-c",
                    "hook.example.event=pre-commit",
                    "-c",
                    "hook.example.command=exit 23",
                    "hook",
                    "run",
                    "--ignore-missing",
                    "pre-commit",
                ],
                ok=None,
            )[0]
            == 23
        )


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


@pytest.mark.parametrize("where", ("file", "message", "last", "older"))
def test_private_name_hints(repo: Repo, where: str) -> None:
    repo.names("# example\n" + TERM)
    lead = "This is the name on line 2 of your private list. "
    if where == "file":
        repo.add("message", TERM)
        out = repo.cli("scan", "--staged", ok=3)
        assert lead + "Take it out of the file." in out
    elif where == "message":
        (repo.root / "example").write_text(TERM)
        out = repo.cli("scan", "--message", "example", ok=3)
        assert lead + "Take it out of the commit message." in out
    else:
        repo.add("note", TERM)
        repo.commit(TERM)
        original = repo.git("rev-parse", "HEAD")[:12]
        if where == "older":
            repo.add("note", "ok")
            repo.commit()
        out = repo.cli("scan", "--range", "HEAD", ok=3)
        expected = lead + f"Change commit {original} before you push."
        assert out.count(expected) == 2
        assert ("git commit --amend" in out) == (where == "last")
    assert TERM not in out


def test_git_aliases_reported_once(repo: Repo) -> None:
    import shutil

    git = shutil.which("git")
    assert git
    first, second = repo.home / "first", repo.home / "second"
    for folder in (first, second):
        folder.mkdir()
        (folder / "git").symlink_to(git)
    repo.env["PATH"] = os.pathsep.join((str(first), str(second), repo.env["PATH"]))
    out = repo.cli("status", ok=3)
    assert "~/first/git" in out
    assert "~/second/git" not in out


def test_select_and_redact(repo: Repo) -> None:
    repo.names()
    repo.add("one", "ok\n" + TERM + "\n")
    (repo.root / "one").write_text("ok\n")
    result = repo.cli("scan", "--staged", ok=3)
    assert "one:2:" in result and "denylist:L1" in result and "product" in result
    assert TERM not in result and str(repo.home) not in result
    repo.cli("scan", "--tree")
    (repo.root / "message").write_text("example\n\n" + TERM + "\n")
    result = repo.cli("scan", "--message", "message", ok=3)
    assert "message:3:" in result and TERM not in result
    repo.add("strange\nname", key())
    result = repo.cli("scan", "--staged", ok=3)
    assert "token." in result and key() not in result and "strange\nname" not in result
    assert "token." in repo.cli("scan", "--tree", ok=3)
    assert TERM not in repo.cli("scan", "--range", TERM, ok=1)


def test_only_new_in_this_commit(repo: Repo) -> None:
    repo.add("old", key())
    repo.commit()
    repo.add("old", "a\n" + key())
    repo.cli("scan", "--staged")
    repo.commit()
    repo.cli("scan", "--range", "HEAD~1..HEAD")
    repo.cli("scan", "--tree", ok=3)
    repo.git("mv", "old", "new")
    out = repo.cli("scan", "--staged", ok=3)
    assert "new:2:" in out and "The same text is now in another file" in out
    repo.commit()
    repo.add("new", key() + "\n" + key(2))
    out = repo.cli("scan", "--staged", ok=3)
    assert "new:2:" in out and "new:1:" not in out
    repo.commit()
    repo.add("new", "safe")
    repo.commit()
    out = repo.cli("scan", "--range", "HEAD~2..HEAD", ok=3)
    assert "new:2:" in out and "new:1:" not in out
    repo.add("again", key())
    repo.commit()
    repo.cli("scan", "--range", "HEAD~2..HEAD", ok=3)


def test_existing_blob_new_name_and_message(repo: Repo) -> None:
    repo.names()
    repo.add("original", "safe")
    repo.commit()
    repo.add(TERM, "safe")
    repo.commit("ok\n\n" + TERM)
    out = repo.cli("scan", "--range", "HEAD~1..HEAD", ok=3)
    assert "redacted" in out and "message:3:" in out and TERM not in out


def test_product_defaults_and_invalid_private_list(repo: Repo) -> None:
    repo.add("settings", "example@" + "z" * 7 + f".io {PRIVATE_ADDRESS}\n")
    repo.cli("scan", "--staged")
    repo.names("# first\nre:[")
    out = repo.cli("scan", "--staged", ok=1)
    assert "line 2" in out and "re:[" not in out
    repo.names("# first")
    repo.add("example.pdf", "%PDF-1.6\n%%EOF\n")
    assert "binary.not_allowed" in repo.cli("scan", "--staged", ok=3)


def test_tracking_policy_and_moves(repo: Repo) -> None:
    repo.names("# line\n" + TERM)
    repo.add("one", TERM)
    repo.add("two", TERM)
    repo.commit()
    config = repo.root / ".git/config"
    before = config.read_bytes()
    if not repo.native():
        repo.cli("protect", ok=3)
        assert before == config.read_bytes()
        return
    out = repo.cli("protect", "--dry-run")
    assert "line 2" in out.lower() and "2 files" in out and TERM not in out
    assert (
        before == config.read_bytes() and not (repo.root / ".git/harness-leak").exists()
    )
    repo.cli("protect")
    installed = config.read_bytes()
    repo.cli("protect")
    assert config.read_bytes() == installed
    assert repo.git("status", "--porcelain") == ""
    assert "product" in repo.cli("status")
    repo.add("three", TERM)
    repo.commit()
    repo.cli("scan", "--tree", ok=3)
    repo.names("example-two\n" + TERM)
    repo.add("three", TERM + "!\n")
    repo.commit()
    repo.add("four", "example-two")
    assert "denylist:L1" in repo.git("commit", "-qm", "safe", ok=1)
    repo.root = repo.root.rename(repo.root.parent / "moved example")
    repo.cli("status")
    repo.git("commit", "-qm", "safe", ok=1)
    repo.cli("unprotect")
    repo.commit()
    repo.cli("unprotect")
    assert repo.git("config", "--get-all", "include.path", ok=1) == ""


def test_unborn_partial_and_late_formatter(repo: Repo) -> None:
    if not repo.native():
        assert "git" in repo.cli("protect", ok=3).lower()
        return
    repo.cli("protect")
    repo.add("one", key())
    text = repo.git("commit", "-qm", "first", ok=1)
    assert "token." in text and key() not in text
    repo.add("one", "first")
    repo.add("two", "first")
    repo.commit()
    repo.add("two", key())
    (repo.root / "one").write_text("changed")
    repo.git("commit", "-qm", "partial", "--", "one")
    assert repo.git("diff", "--cached", "--name-only") == "two"
    repo.add("two", "changed")
    repo.git("commit", "-qm", key(), ok=1)
    hook = repo.root / ".git/hooks/pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nprintf '%s' '" + key() + "' >one\ngit add -- one\n")
    hook.chmod(0o700)
    assert "one:1:" in repo.git("commit", "-qm", "formatter", ok=1)
    hook.unlink()
    repo.add("one", "safe")
    repo.git("commit", "--amend", "-qm", key(), ok=1)
    repo.git("commit", "--amend", "-qm", "safe")


def test_worktree_and_conflict(repo: Repo) -> None:
    repo.add("one", "one")
    repo.commit()
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    original = repo.root
    sibling = original.parent / "side"
    repo.git("worktree", "add", "-q", "-b", "other", str(sibling))
    repo.root = sibling
    repo.add("one", key())
    repo.git("commit", "-qm", "bad", ok=1)
    repo.add("one", "other")
    repo.add("theirs", key())
    repo.git("commit", "--no-verify", "-qm", "other")
    repo.root = original
    repo.add("one", "main")
    repo.commit()
    repo.git("merge", "--no-edit", "other", ok=1)
    repo.add("one", key(2))
    out = repo.git("commit", "-qm", "merge", ok=1)
    assert "one:1:" in out and "theirs" not in out
    repo.add("one", "resolved")
    repo.commit()
    repo.cli("scan", "--range", "other..HEAD")
    assert "theirs" in repo.cli("scan", "--range", "HEAD^1..HEAD", ok=3)


def test_push_coverage(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.names()
    repo.add("one", key())
    repo.commit()
    remote = repo.root.parent / "remote"
    repo.publish(remote, "HEAD:refs/heads/main")
    repo.git("remote", "add", "example", str(remote))
    repo.cli("protect")
    repo.add("one", "safe")
    repo.commit()

    def push(ref: str = "main:refs/heads/next", *, ok: int = 0) -> str:
        return repo.git("push", "--dry-run", "example", ref, ok=ok)

    push()
    repo.add("new", key(2))
    repo.git("commit", "-qm", "skipped", "--no-verify")
    repo.add("new", "clean tip")
    repo.commit()
    out = push(ok=1)
    assert "new:1:" in out and "one:1:" not in out
    repo.publish(remote, "HEAD:refs/heads/main")
    repo.git("tag", "-a", "example-tag", "-m", TERM)
    assert "denylist:L1" in push("refs/tags/example-tag", ok=1)
    assert "denylist:L1" in push("main:refs/heads/acmeexample", ok=1)
    other = repo.root.parent / "other"
    repo.git("init", "--bare", "-q", str(other))
    repo.git("remote", "set-url", "example", str(other))
    out = push(ok=1)
    assert "full history" in out and "one:1:" in out
    assert repo.git("--git-dir=" + str(other), "for-each-ref") == ""


def test_broken_and_disabled(repo: Repo) -> None:
    repo.add("one", "example")
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    initial = repo.git("config", "--get", "hook.harness-commit-msg.command")
    assert initial
    repo.git("config", "hook.harness-commit-msg.enabled", "false")
    repo.cli("status", ok=3)
    repo.git("config", "--unset", "hook.harness-commit-msg.enabled")
    repo.cli("status")
    launcher = repo.root / ".git/harness-leak/run"
    launcher.unlink()
    repo.cli("status", ok=3)
    out = repo.git("commit", "-qm", "good")
    assert len(out.splitlines()) == 1 and "not checked" in out
    remote = repo.root.parent / "remote"
    repo.git("init", "--bare", "-q", str(remote))
    out = repo.git("push", "--dry-run", str(remote), "main", ok=1)
    assert "uv run harness onboard" not in out
    assert (
        'uv sync --frozen --reinstall-package harness-cli && export PATH="$PWD/.venv/bin:$PATH"'
        in out.splitlines()
    )
    assert "harness leak protect" in out.splitlines()
    repo.env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + repo.env["PATH"]
    repo.call(["/bin/sh", "-c", "harness leak protect"])
    repo.cli("status")
    repo.git("push", "--dry-run", str(remote), "main")
    repo.cli("unprotect")


def test_no_terminal_no_approval(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    repo.add("one", key())
    out = repo.cli("scan", "--staged", ok=3)
    identifier = out.split("harness leak approve ", 1)[1].split()[0]
    assert "terminal" in repo.cli("approve", identifier, ok=3, data=b"yes\n")
    repo.cli("scan", "--staged", ok=3)
    assert key() not in (repo.root / ".git/harness-leak/state.json").read_text()


def test_invalid_record_does_not_claim_protection(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    state = repo.root / ".git/harness-leak/state.json"
    state.write_text(state.read_text().replace('"strict": false', '"strict": "no"'))
    assert "leak_state_invalid" in repo.cli("status", ok=1)
    repo.cli("unprotect")


def _strict_checkout(repo: Repo) -> None:
    for marker in (
        "packages/harness-cli/pyproject.toml",
        "packages/harness-core/pyproject.toml",
        "skills/manifest.json",
    ):
        (repo.root / marker).parent.mkdir(parents=True, exist_ok=True)
        repo.add(marker, "example")


def test_strict_rules_only_committed_allowance(repo: Repo) -> None:
    _strict_checkout(repo)
    repo.commit()
    repo.add("leak-allow-binary", "example.bin fixture\n")
    repo.add("example.bin", "\0example")
    assert "strict" in repo.cli("scan", "--staged", ok=3)
    repo.git("commit", "-qm", "policy", "--", "leak-allow-binary")
    repo.cli("scan", "--staged")
    repo.add("settings", PRIVATE_ADDRESS)
    assert "strict" in repo.cli("scan", "--staged", ok=3)


def test_a_key_in_an_allowed_archive_is_named_with_its_commit(repo: Repo) -> None:
    from zipfile import ZipFile

    _strict_checkout(repo)
    repo.add("leak-allow-binary", "example.zip fixture\n")
    repo.commit()
    with ZipFile(repo.root / "example.zip", "w") as archive:
        archive.writestr("note.txt", key())
    repo.git("add", "--", "example.zip")
    repo.commit()
    tip = repo.git("rev-parse", "HEAD")[:12]
    out = repo.cli("scan", "--range", "HEAD~1..HEAD", ok=3)
    assert f"commit {tip}  token.github at example.zip!note.txt" in out


def test_an_archive_that_nobody_can_read_comes_back_with_a_finding(repo: Repo) -> None:
    _strict_checkout(repo)
    repo.add("leak-allow-binary", "example.zip fixture\n")
    (repo.root / "example.zip").write_bytes(b"PK\3\4" + bytes(40))
    repo.git("add", "--", "example.zip")
    repo.commit()
    repo.git("branch", "topic")
    repo.git("rm", "-q", "example.zip")
    repo.commit()
    repo.git("switch", "-q", "topic")
    repo.add("mine", "mine")
    repo.commit()
    repo.git("merge", "-q", "-s", "ours", "--no-edit", "main")
    out = repo.cli("scan", "--range", "main..topic", ok=3)
    assert "(a merge that brought it back)  scan." in out and "example.zip" in out


def test_file_replaced_with_linked_parent(repo: Repo) -> None:
    (repo.root / "sub").mkdir()
    repo.add("sub/one", "old")
    repo.commit()
    (repo.root / "sub/one").unlink()
    (repo.root / "sub").rmdir()
    (repo.home / "one").write_text(key())
    (repo.root / "sub").symlink_to(repo.home)
    repo.cli("scan", "--tree")


def _terminal(repo: Repo, identifier: str, answer: bytes) -> tuple[int, str]:
    master, slave = os.openpty()
    try:
        with subprocess.Popen(
            [
                sys.executable,
                "-m",
                "harness_cli",
                "leak",
                "approve",
                *identifier.split(),
            ],
            cwd=repo.root,
            env=repo.env,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        ) as proc:
            try:
                os.write(master, answer + b"\n")
                # Drain while the command prints. A full terminal can block
                # it before the prompt. Only the child should hold the slave.
                os.close(slave)
                slave = -1
                deadline = time.monotonic() + 45
                output = bytearray()
                while True:
                    remaining = deadline - time.monotonic()
                    if (
                        remaining <= 0
                        or not select.select([master], [], [], remaining)[0]
                    ):
                        raise subprocess.TimeoutExpired(proc.args, 45)
                    try:
                        chunk = os.read(master, 8192)
                    except OSError as exc:
                        if exc.errno == errno.EIO:  # Linux signals PTY EOF this way.
                            break
                        raise
                    if not chunk:
                        break
                    output.extend(chunk)
                code = proc.wait(timeout=max(0, deadline - time.monotonic()))
            except BaseException:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                raise
            return code, output.decode()
    finally:
        if slave >= 0:
            os.close(slave)
        os.close(master)


def test_scoped_approval_and_revoke(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    repo.add("one", "first\n" + key())
    output = repo.cli("scan", "--staged", ok=3)
    identifier = output.split("harness leak approve ", 1)[1].split()[0]
    assert _terminal(repo, identifier, b"no")[0] == 3
    repo.cli("scan", "--staged", ok=3)
    code, shown = _terminal(repo, identifier, b"yes")
    assert code == 0 and "one:2" in shown and key() not in shown
    assert identifier in repo.cli("status")
    repo.add("one", key() + "\nrelated change")
    repo.cli("scan", "--staged")
    repo.add("other", key())
    assert "other:1:" in repo.cli("scan", "--staged", ok=3)
    repo.add("other", "safe")
    repo.add("one", key(2))
    repo.cli("scan", "--staged", ok=3)
    repo.add("one", key())
    repo.cli("revoke", identifier)
    repo.cli("scan", "--staged", ok=3)


def test_cache_not_required_for_verdict(repo: Repo) -> None:
    repo.env["XDG_STATE_HOME"] = str(repo.home / "state")
    (repo.home / "state").write_text("unavailable")
    repo.add("one", "safe")
    repo.cli("scan", "--staged")
    repo.add("one", key())
    repo.cli("scan", "--staged", ok=3)


def test_existing_hooks_get_arguments_stdin_and_late_message(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.names()
    hooks = repo.root / "example-hooks"
    hooks.mkdir()
    repo.git("config", "core.hooksPath", hooks.name)
    later = hooks / "commit-msg"
    later.write_text("#!/bin/sh\nprintf '\\n%s\\n' '" + TERM + '\' >>"$1"\n')
    later.chmod(0o700)
    remote = repo.root.parent / "remote"
    repo.git("init", "--bare", "-q", str(remote))
    repo.git("remote", "add", "example", str(remote))
    repo.cli("protect")
    repo.add("one", "safe")
    repo.commit()
    assert TERM in repo.git("log", "-1", "--format=%B")
    other = hooks / "pre-push"
    other.write_text('#!/bin/sh\ntest "$1" = example && cat > received\n')
    other.chmod(0o700)
    out = repo.git("push", "--dry-run", "example", "main", ok=1)
    assert "denylist:L1" in out and TERM not in out
    tip = repo.git("rev-parse", "HEAD")
    assert (
        repo.root / "received"
    ).read_text() == f"refs/heads/main {tip} refs/heads/main {'0' * len(tip)}\n"
    repo.cli("unprotect")
    assert repo.git("config", "core.hooksPath") == hooks.name
    assert other.is_file() and later.is_file()


def test_finished_objects_ignore_local_display_replacements(repo: Repo) -> None:
    repo.add("one", "safe")
    repo.commit()
    repo.add("one", key())
    repo.commit()
    repo.git("replace", "HEAD:one", "HEAD^:one")
    assert "token." in repo.cli("scan", "--range", "HEAD^..HEAD", ok=3)


def test_git_storing_but_ignoring_event_is_not_supported(repo: Repo) -> None:
    import shlex
    import shutil

    real = shutil.which("git")
    assert real
    wrapper = repo.home / "git"
    wrapper.write_text(
        "#!/bin/sh\ncase \"$*\" in *'hook run'*) exit 0;; esac\nexec "
        + shlex.quote(real)
        + ' "$@"\n'
    )
    wrapper.chmod(0o700)
    repo.env["PATH"] = str(repo.home) + os.pathsep + repo.env["PATH"]
    config = repo.root / ".git/config"
    before = config.read_bytes()
    out = repo.cli("protect", ok=3)
    assert "cannot run" in out and "aren't checked" in out
    assert before == config.read_bytes()
    assert not (repo.root / ".git/harness-leak").exists()


def test_range_reports_the_introducing_commit(repo: Repo) -> None:
    repo.add("one", "baseline")
    repo.commit()
    repo.add("one", key())
    repo.commit()
    introduced = repo.git("rev-parse", "HEAD")
    repo.add("one", "clean tip")
    repo.commit()
    out = repo.cli("scan", "--range", "HEAD~2..HEAD", ok=3)
    assert introduced[:12] in out and "one:1:" in out and key() not in out


def test_identity_exemption_stops_at_recorded_fields(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.names()
    repo.git("config", "user.name", TERM)
    repo.cli("protect")
    repo.add("one", "safe")
    repo.commit()
    repo.add("two", "safe")
    assert "denylist:L1" in repo.git("commit", "-qm", TERM, ok=1)
    out = repo.git(
        "-c", "user.email=other" + "@example.com", "commit", "-qm", "safe", ok=1
    )
    assert "identity_changed" in out and "denylist:L1" in out and TERM not in out
    repo.commit()
    repo.cli("scan", "--range", "HEAD~1..HEAD")


def test_second_stager_and_automatic_merge(repo: Repo) -> None:
    repo.add("one", "base")
    repo.commit()
    repo.git("switch", "-qc", "other")
    repo.add("two", key())
    repo.commit()
    repo.git("switch", "-q", "main")
    repo.add("three", "ours")
    repo.commit()
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    repo.git("merge", "--no-edit", "other")
    hook = repo.root / ".git/hooks/pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        '#!/bin/sh\nunset GIT_INDEX_FILE\ngit add -- three >/dev/null 2>&1\necho "$?" >result\n'
    )
    hook.chmod(0o700)
    (repo.root / "one").write_text("new")
    (repo.root / "three").write_text(key(2))
    repo.git("commit", "-qm", "partial", "--", "one")
    assert (repo.root / "result").read_text().strip() != "0"
    assert repo.git("show", "HEAD:three") == "ours"
    repo.add("one", "another edit")
    assert "three:1:" in repo.git("commit", "-qm", "ordinary", ok=1)
    assert (repo.root / "result").read_text().strip() == "0"


def test_rewrites_nested_tags_deletes_and_multiple_refs(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.names()
    repo.add("one", "old")
    repo.commit()
    old = repo.git("rev-parse", "HEAD")
    repo.cli("protect")
    repo.add("one", key())
    repo.git("commit", "--amend", "--no-verify", "-qm", "new")
    new = repo.git("rev-parse", "HEAD")
    zero = "0" * len(old)
    delete = f"(delete) {zero} refs/heads/acmeexample {old}\n"
    update = f"HEAD {new} refs/heads/main {old}\n"
    args = ("_hook", "pre-push", "example", "local")
    repo.cli(*args, data=delete.encode())
    assert "one:1:" in repo.cli(*args, data=(delete + update).encode(), ok=3)
    repo.git("tag", "-a", "inner", "-m", TERM, old)
    repo.git("tag", "-a", "outer", "-m", "safe", "inner")
    outer = repo.git("rev-parse", "outer")
    tag = f"refs/tags/outer {outer} refs/tags/outer {zero}\n"
    out = repo.cli(*args, data=tag.encode(), ok=3)
    assert "message:1:" in out and TERM not in out
    repo.cli(*args, data=b"invalid\n", ok=3)


def test_gitlink_shallow_history_and_ordinary_work(repo: Repo) -> None:
    repo.add("one", "old")
    repo.commit()
    repo.add("bundle.js", "example();" * 20000)
    repo.add("example.lock", "sample=1\n" * 20000)
    repo.commit()
    # Make the current tip a shallow boundary in this disposable repository.
    (repo.root / ".git/shallow").write_text(repo.git("rev-parse", "HEAD") + "\n")
    repo.git(
        "update-index",
        "--add",
        "--cacheinfo",
        "160000",
        repo.git("rev-parse", "HEAD"),
        "module",
    )
    repo.cli("scan", "--staged")
    repo.commit()
    tip = repo.git("rev-parse", "HEAD")
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    assert "Private names" in repo.cli("protect")
    payload = f"HEAD {tip} refs/heads/main {'0' * len(tip)}\n".encode()
    assert "Private names" not in repo.cli(
        "_hook", "pre-push", "example", "local", data=payload
    )
    repo.names()
    repo.git("update-index", "--add", "--cacheinfo", "160000", tip, "acmeexample")
    assert "denylist:L1" in repo.cli("scan", "--staged", ok=3)


def test_latest_address_cannot_hide_older_tracking_tip(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.add("one", key())
    repo.commit()
    repo.git("update-ref", "refs/remotes/example/main", "HEAD")
    other = repo.root.parent / "other"
    repo.git("init", "--bare", "-q", str(other))
    repo.git("remote", "add", "example", "local")
    repo.cli("protect")
    repo.git("remote", "set-url", "example", str(other))
    repo.git("switch", "--orphan", "empty")
    repo.add("safe", "safe")
    repo.commit()
    assert "Checking full history" in repo.git("push", "--dry-run", "example", "empty")
    assert repo.git("rev-parse", "refs/remotes/example/main") == repo.git(
        "rev-parse", "main"
    )
    out = repo.git("push", "--dry-run", "example", "main", ok=1)
    assert "token." in out


def test_repeated_protection_after_change_keeps_old_tips_untrusted(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.add("one", key())
    repo.commit()
    repo.git("update-ref", "refs/remotes/example/main", "HEAD")
    repo.git("remote", "add", "example", "local")
    repo.cli("protect")
    repo.git("remote", "set-url", "example", "other")
    repo.cli("protect")
    tip = repo.git("rev-parse", "HEAD")
    raw = f"HEAD {tip} refs/heads/main {'0' * len(tip)}\n".encode()
    out = repo.cli("_hook", "pre-push", "example", "other", data=raw, ok=3)
    assert "token." in out


@pytest.mark.parametrize("broken", ["", "#!/bin/sh\nexec /missing/example\n"])
def test_failed_launcher_warns_on_commit_and_refuses_push(
    repo: Repo, broken: str
) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    launcher = repo.root / ".git/harness-leak/run"
    launcher.write_text(broken)
    repo.add("one", "safe")
    out = repo.git("commit", "-qm", "safe")
    assert len(out.splitlines()) == 1 and "not checked" in out
    remote = repo.root.parent / "remote"
    repo.git("init", "--bare", "-q", str(remote))
    out = repo.git("push", "--dry-run", str(remote), "main", ok=1)
    assert "harness leak protect" in out.splitlines()
    command = next(line for line in out.splitlines() if line.startswith("git config "))
    assert (
        command
        == "git config --local --fixed-value --unset-all include.path harness-leak/hooks.config"
    )
    repo.call(["/bin/sh", "-c", command])
    repo.git("push", "--dry-run", str(remote), "main")


def test_path_and_value_are_never_shown_in_client_report(repo: Repo) -> None:
    import shutil

    repo.names()
    real = shutil.which("git")
    assert real
    folder = repo.root.parent / TERM
    folder.mkdir()
    (folder / "git").symlink_to(real)
    repo.env["PATH"] += os.pathsep + str(folder)
    assert TERM not in repo.cli("status", ok=3)


@pytest.mark.parametrize(
    "variable",
    [
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CODEX_THREAD_ID",
        "CODEX_SHELL",
        "AI_AGENT",
    ],
)
def test_agent_terminal_cannot_approve(repo: Repo, variable: str) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    repo.add("one", key())
    out = repo.cli("scan", "--staged", ok=3)
    identifier = out.split("harness leak approve ", 1)[1].split()[0]
    repo.env[variable] = TERM
    code, message = _terminal(repo, identifier, b"yes")
    assert code == 3 and variable in message and "normal terminal" in message
    assert TERM not in message and key() not in message
    repo.cli("scan", "--staged", ok=3)


@pytest.fixture
def asked(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., tuple[Any, int]]:
    """What a push of these to this address looks through, and how often it asks the remote."""
    for name, value in repo.env.items():
        monkeypatch.setenv(name, value)
    from harness_core.leak import repository
    from harness_core.leak.review import push_selection

    def ask(address: object, *rows: tuple[str, str]) -> tuple[Any, int]:
        raw = "".join(f"x {t} refs/heads/b{n} {o}\n" for n, (t, o) in enumerate(rows))
        here = repository.Repository.at(repo.root)
        with patch.object(repository, "git", wraps=repository.git) as calls:
            out = push_selection(here, raw.encode(), str(address))
        return out, sum("fetch" in call.args for call in calls.call_args_list)

    return ask


def test_the_remote_is_asked_once_and_only_for_what_it_did_not_name(
    repo: Repo, asked: Callable[..., tuple[Any, int]]
) -> None:
    there = repo.root.parent / "there"
    repo.add("one", "base")
    repo.commit()
    base = repo.git("rev-parse", "HEAD")
    repo.publish(there, "HEAD:refs/heads/main")
    repo.add("one", "outgoing")
    repo.commit()
    tip = repo.git("rev-parse", "HEAD")
    new, lacked = "0" * 40, "f" * 40
    for rows, times in (
        # The remote has this branch, and has just said where it is. Or it is to be deleted.
        ([(tip, base)], 0),
        ([(new, tip)], 0),
        ([(tip, new)], 1),
        # Somebody else has pushed onto it, and we never fetched that.
        ([(tip, lacked)], 1),
        ([(tip, new), (base, new), (tip, base), (new, tip)], 1),
    ):
        out, questions = asked(there, *rows)
        assert (out.commits, questions) == ([tip] * ((new, tip) not in rows[:1]), times)
        assert not out.unanswered
    # An address that is new here is not trusted, and not asked.
    out, questions = asked("", (tip, base))
    assert (out.commits, questions) == ([tip, base], 0)


@pytest.mark.parametrize("since", ["deleted", "rewritten", "made anew", "in a mirror"])
def test_what_the_last_fetch_saw_there_is_no_proof(repo: Repo, since: str) -> None:
    """A key went out by mistake and was fetched here. Somebody takes it away there. A new branch would bring it back."""
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    there = repo.root.parent / "there"
    repo.add("one", "one")
    repo.commit()
    repo.publish(there, "HEAD:refs/heads/main")
    repo.git("remote", "add", "example", str(there))
    repo.cli("protect")
    repo.git("switch", "-qc", "topic")
    repo.add("two", key())
    repo.git("commit", "--no-verify", "-qm", "by mistake")
    repo.publish(there, "HEAD:refs/heads/topic")
    repo.git("fetch", "-q", "example")
    repo.add("two", "two")
    repo.commit()
    push = ("push", "--dry-run", "example", "topic:refs/heads/next")
    assert "token." not in repo.git(*push)
    if since == "in a mirror":
        # Only there it still is. Every fetch goes there, and every push to the real one.
        mirror = shutil.copytree(there, there.with_name("mirror"))
        repo.git("config", f"url.{mirror}.insteadOf", str(there))
        repo.git("config", f"url.{there}.pushInsteadOf", str(there))
    if since in ("deleted", "in a mirror"):
        repo.git(f"--git-dir={there}", "update-ref", "-d", "refs/heads/topic")
    elif since == "rewritten":
        repo.publish(there, "+main:refs/heads/topic")
    else:
        shutil.rmtree(there)
        repo.git("init", "--bare", "-q", str(there))
    assert repo.git("rev-parse", "example/topic") == repo.git("rev-parse", "HEAD~1")
    assert "two:1:" in repo.git(*push, ok=1)


@pytest.mark.parametrize(
    "name", ["heads/main", "tags/v1", os.fsdecode(b"heads/caf\xe9")]
)
def test_what_went_on_there_is_no_reason_to_look_through_all(
    repo: Repo, name: str
) -> None:
    """An ordinary day. What we lack is only looked at, and nothing of it stays here."""
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    # After a commit Git tidies up in the background. Here only the push may do anything.
    repo.git("config", "maintenance.auto", "false")
    there = repo.root.parent / "there"
    repo.add("one", key())
    repo.commit()
    repo.git("switch", "-qc", "other")
    repo.add("two", "somebody else")
    repo.commit()
    repo.publish(there, f"other:refs/{name}")
    repo.git("switch", "-q", "main")
    repo.git("branch", "-qD", "other")
    repo.git("reflog", "expire", "--expire=now", "--all")
    repo.git("prune", "--expire=now")
    repo.git("remote", "add", "example", str(there))
    repo.cli("protect")
    repo.add("three", "mine")
    repo.commit()

    def here() -> list[tuple[str, int]]:
        files = (repo.root / ".git").rglob("*")
        return sorted((str(f), f.stat().st_mtime_ns) for f in files if f.is_file())

    repo.git("config", "maintenance.auto", "true")
    before = here()
    repo.env["GIT_TRACE"] = str(repo.home / "trace")
    out = repo.git("push", "--dry-run", "example", "main:refs/heads/next")
    assert "token." not in out and "Checking" not in out
    assert here() == before
    assert "git maintenance" not in (repo.home / "trace").read_text()


def test_without_an_answer_only_what_the_remote_named_is_left_out(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.add("one", key())
    repo.commit()
    base = repo.git("rev-parse", "HEAD")
    # What we saw there last doesn't count either.
    repo.git("update-ref", "refs/remotes/example/main", "HEAD")
    repo.git("remote", "add", "example", "gone")
    repo.cli("protect")
    repo.add("one", "clean")
    repo.commit()
    tip = repo.git("rev-parse", "HEAD")
    new = f"HEAD {tip} refs/heads/next {'0' * 40}\n"
    known = f"HEAD {tip} refs/heads/main {base}\n"
    why = "because the remote did not say what it has"
    hook = ("_hook", "pre-push", "example", "gone")
    out = repo.cli(*hook, data=new.encode(), ok=3)
    assert why in out and "one:1:" in out
    assert why in repo.cli(*hook, data=(new + known).encode())
    assert "Checking" not in repo.cli(*hook, data=known.encode())


@pytest.mark.parametrize(
    "remote", ["wants a password", "has no key of ours", "is deaf"]
)
def test_a_push_waits_for_nobody_while_it_asks(
    repo: Repo,
    asked: Callable[..., tuple[Any, int]],
    monkeypatch: pytest.MonkeyPatch,
    remote: str,
) -> None:
    from harness_core.leak import repository

    repo.add("one", "one")
    repo.commit()
    tip = repo.git("rev-parse", "HEAD")
    mark = repo.home / "somebody was asked"
    program = repo.home / "program"
    program.write_text(f"#!/bin/sh\necho \"$SSH_ASKPASS_REQUIRE\" >>'{mark}'\nexit 1\n")
    program.chmod(0o700)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "http:ssh:git")
    monkeypatch.setenv("GIT_ASKPASS", str(program))
    monkeypatch.setenv("GIT_SSH_COMMAND", str(program))
    monkeypatch.setattr(repository, "ASK_S", 2 if remote == "is deaf" else 40)

    class Wants(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="example"')
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Wants) as server,
        socket.socket() as deaf,
    ):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        deaf.bind(("127.0.0.1", 0))
        deaf.listen()
        address = {
            "wants a password": f"http://127.0.0.1:{server.server_port}/there",
            "has no key of ours": "ssh://example.invalid/there",
            "is deaf": f"git://127.0.0.1:{deaf.getsockname()[1]}/there",
        }[remote]
        began = time.monotonic()
        out, questions = asked(address, (tip, "0" * 40))
        server.shutdown()
    assert (out.unanswered, out.commits, questions) == (True, [tip], 1)
    assert time.monotonic() - began < 20
    # The program for ssh runs, and is told to ask nobody.
    said = set(mark.read_text().split()) if mark.exists() else set[str]()
    assert said == ({"never"} if remote == "has no key of ours" else set())


def test_single_revision_checks_the_root(repo: Repo) -> None:
    repo.add("one", key())
    repo.commit()
    first = repo.git("rev-parse", "HEAD")
    repo.add("one", "clean")
    repo.commit()
    repo.cli("scan", "--range", "HEAD~1..HEAD")
    out = repo.cli("scan", "--range", "HEAD", ok=3)
    assert first[:12] in out and "one:1:" in out and key() not in out


@pytest.mark.parametrize("when", ["before", "after"])
def test_split_destination_new_fetch_cannot_bound_push(repo: Repo, when: str) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.names()
    private = repo.root.parent / "private.git"
    public = repo.root.parent / "public.git"
    for path in (private, public):
        repo.git("init", "--bare", "-q", str(path))
    repo.git("remote", "add", "example", str(private))
    if when == "before":
        repo.git("remote", "set-url", "--push", "example", str(public))
    repo.add("one", "baseline")
    repo.commit()
    repo.cli("protect")
    if when == "after":
        repo.git("remote", "set-url", "--push", "example", str(public))
        repo.git("push", "--dry-run", "example", "main:refs/heads/first")
    repo.add("one", TERM)
    repo.git("commit", "--no-verify", "-qm", "intermediate")
    repo.add("one", "clean")
    repo.commit()
    repo.git("update-ref", "refs/remotes/example/main", "HEAD")
    repo.add("extra", "topic")
    repo.commit()
    out = repo.git("push", "--dry-run", "example", "main:refs/heads/topic", ok=1)
    assert "denylist:L1" in out and TERM not in out
    assert repo.git("--git-dir=" + str(public), "for-each-ref") == ""


@pytest.mark.parametrize(
    ("push", "same"),
    [
        ("git@example.com:acme/example.git", True),
        ("ssh://git@EXAMPLE.com:22/acme/example.git/", True),
        ("http://example.com:80/acme/example", True),
        ("ssh://git@example.com:9999/acme/example", False),
        ("git@example.com:acme/other.git", False),
        ("git@other.example.com:acme/example.git", False),
        ("example::acme/example", False),
    ],
)
def test_one_place_can_have_several_addresses(
    repo: Repo, push: str, same: bool
) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    # Git may use files only in here, so none of these is ever contacted.
    repo.git("remote", "add", "example", "https://example.com:443/acme/example/")
    repo.add("one", "clean")
    repo.commit()
    repo.cli("protect")
    tip = repo.git("rev-parse", "HEAD")
    raw = f"HEAD {tip} refs/heads/example {'0' * len(tip)}\n".encode()
    report = repo.cli("_hook", "pre-push", "example", push, data=raw)
    assert ("because this remote address is new" in report) == (not same)
    assert ("because the remote did not say" in report) == same


def test_split_receiver_rechecks_after_approval_revoked(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.add("one", key())
    repo.commit()
    repo.cli("protect")
    tip = repo.git("rev-parse", "HEAD")
    args = ("_hook", "pre-push", "example", "public.git")
    payload = f"HEAD {tip} refs/heads/topic {'0' * len(tip)}\n".encode()
    report = repo.cli(*args, data=payload, ok=3)
    identifier = report.split("harness leak approve ", 1)[1].split()[0]
    assert _terminal(repo, identifier, b"yes")[0] == 0
    repo.cli(*args, data=payload)
    repo.cli(*args, data=payload)
    repo.cli("revoke", identifier)
    assert "token." in repo.cli(*args, data=payload, ok=3)


@pytest.mark.parametrize(
    "filename,member",
    [
        ("example.xlsx", "xl/printerSettings/printerSettings1.bin"),
        ("example.zip", ".DS_Store"),
        ("example.jar", "example.class"),
    ],
)
def test_one_approval_covers_unscannable_member_but_not_private_text(
    repo: Repo, filename: str, member: str
) -> None:
    from zipfile import ZipFile

    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.names()
    repo.cli("protect")

    def write(note: str) -> None:
        with ZipFile(repo.root / filename, "w") as archive:
            archive.writestr(member, b"\0" * 20)
            archive.writestr("notes.txt", note)
        repo.git("add", "--", filename)

    write("public")
    for mode in ("--tree", "--staged"):
        out = repo.cli("scan", mode, ok=3)
        assert out.count("binary.not_allowed") == 1 and "scan.unsupported" not in out
        assert out.count("harness leak approve") == 1
    out = repo.git("commit", "-qm", "first", ok=1)
    identifier = out.split("harness leak approve ", 1)[1].split()[0]
    assert _terminal(repo, identifier, b"yes")[0] == 0
    repo.commit()
    write(TERM + "\n" + key())
    out = repo.cli("scan", "--staged", ok=3)
    assert out.count("binary.not_allowed") == 1 and "scan.unsupported" not in out
    assert "denylist:L1" in out and "token." in out
    assert TERM not in out and key() not in out


def test_product_commit_examples_and_new_findings(repo: Repo) -> None:
    import secrets

    login = "acme-" + secrets.token_hex(4)
    home = "/" + "home/"
    repo.env["USER"] = login
    repo.names()
    ordinary = [
        "DATABASE_URL=postgresql://" + "postgres:postgres" + "@localhost:5432/app",
        "MQ=amqp://" + "guest:guest" + "@rabbitmq:5672/",
        'url = f"https://' + "{user}:{password}" + '@proxy.example.com"',
        "# Format: postgresql+asyncpg://" + "user:pw" + "@host:5432/db",
        'open("https://' + "u:p" + '@hook.test/")',
        '<img src="' + home + 'hero-1800.jpg"> and ' + home + "agents/logo.svg",
        "GET /" + "users/42/settings",
        'ip == "fe' + '80::1", ["fc' + '00::", 7], ["100.' + '64.0.0", 10]',
        "The bearer " + "SubjectConfirmation names the service.",
        "WWW-Authenticate: Bearer " + 'resource_metadata="https://example.com"',
        "curl -H 'authorization: Bearer " + "not-a-real-session'",
        "const INVITE_TOKEN = " + "'/invite/([A-Za-z0-9_-]+)';",
    ]
    for number, line in enumerate(ordinary):
        repo.add(f"ordinary{number}", line + "\n")
    repo.commit()
    secret = secrets.token_urlsafe(27) + "7a"
    blocked = [
        ("token.dsn", "postgresql://app:" + secret + "@db:5432/app"),
        ("token.generic", "Authorization: Bearer " + secret),
        ("token.generic", 'API_KEY = "' + secret + '"'),
        ("path.home", home + login + "/example"),
        ("addr.ipv4_tailnet", "100." + "72.123.45"),
        ("denylist:L1", TERM),
    ]
    for number, (_, line) in enumerate(blocked):
        repo.add(f"blocked{number}", line + "\n")
    repo.commit()
    report = repo.cli("scan", "--range", "HEAD~1..HEAD", ok=3)
    for number, (rule, _) in enumerate(blocked):
        assert any(
            rule in line and f"blocked{number}:1:" in line
            for line in report.splitlines()
        )
    assert secret not in report and TERM not in report and login not in report
    repo.cli("scan", "--range", "HEAD~1")


def _approval_ids(report: str) -> list[str]:
    command = "harness leak approve "
    assert report.count(command) == 1
    return report.strip().splitlines()[-1].split(command)[1].split()


def _pending(repo: Repo) -> int:
    import json

    state = repo.root / ".git/harness-leak/state.json"
    return len(json.loads(state.read_bytes())["approvals"])


def test_log_flood_is_one_note_at_commit_and_silent_at_push(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.env["USER"] = "example-login"
    repo.names()
    repo.cli("protect")
    names = [f"log{i:02}.txt" for i in range(40)]
    for name in names:
        (repo.root / name).write_text(
            "\n\n" + ("xx xx /" + "home/example-login/project\n") * 150
        )
    repo.git("add", "--", *names)
    code, report = repo.call(["git", "commit", "-qm", "example"], ok=None)
    assert (code, len(report.splitlines())) == (0, 1)
    assert "40 files" in report and "log00.txt:3:7" in report
    assert "example-login" not in report and _pending(repo) == 0
    remote = repo.root.parent / "receiver"
    repo.git("init", "--bare", "-q", str(remote))
    assert "path.home" not in repo.git("push", "--dry-run", str(remote), "main")
    assert _pending(repo) == 0
    short = repo.cli("scan", "--range", "HEAD")
    assert "Notes" in short and "20 more in 20 files" in short
    full = repo.cli("scan", "--range", "HEAD", "--all")
    assert full.count("path.home") == 40 and full.count("150 places") == 40
    assert "log00.txt:3:7" in full and "approve" not in full


def _note_values() -> dict[str, str]:
    return {
        "path.home": "/" + "home/example-login/work",
        "path.uid_runtime": "/run/user/" + str(1234) + "/bus",
        "addr.ipv4_tailnet": "100." + "72.123.45",
        "addr.tailnet_host": "example." + "tail123abc.ts.net",
        "ref.t3": "t3-" + "thread://v2/" + "12ab34cd",
    }


def test_product_notes_do_not_hide_private_names_or_change_strict(repo: Repo) -> None:
    repo.env["USER"] = "example-login"
    rules = _note_values()
    text = "\n".join(rules.values()) + "\n"
    repo.add("one", text * 2)
    product = repo.cli("scan", "--staged")
    assert "Notes" in product and all(r in product for r in rules)
    repo.names("example-login")
    assert "denylist:L1" in repo.cli("scan", "--tree", ok=3)
    repo.names("# empty")
    _strict_checkout(repo)
    strict = repo.cli("scan", "--staged", ok=3)
    assert "Notes" not in strict and all(r in strict for r in rules)
    assert "example-login" not in product + strict


@pytest.mark.parametrize("count", (20, 21, 1000))
def test_grouped_report_cap_by_value(repo: Repo, count: int) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    repo.add("changes", "\n\n" + "".join((key(i) + "\n") * 2 for i in range(count)))
    short = repo.cli("scan", "--staged", ok=3)
    assert short.count("token.github") == 20
    assert "changes:3:1" in short and short.count("2 places") == 20
    assert len(_approval_ids(short)) == _pending(repo) == 20
    assert ("harness leak scan --staged --all" in short) == (count > 20)
    if count > 20:
        assert f"{count - 20} more in 1 file" in short
    assert key(1) not in short


def test_batch_approval_and_removal_are_atomic(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    # Make the transcript longer than a single 8 KiB read with 30 IDs.
    folder = Path("example" * 19) / ("sample" * 22)
    (repo.root / folder).mkdir(parents=True)
    files = [str(folder / f"{i:02}.pdf") for i in range(30)]
    for name in files:
        (repo.root / name).write_text("%PDF-1.6\n%%EOF\n")
    repo.git("add", "--", *files)
    brief = repo.git("commit", "-qm", "examples", ok=1)
    assert "10 more in 10 files" in brief
    assert len(_approval_ids(brief)) == _pending(repo) == 20
    full = repo.cli("scan", "--staged", "--all", ok=3)
    ids = _approval_ids(full)
    assert len(set(ids)) == _pending(repo) == 30
    unknown = "f" * 16
    batch = " ".join(ids)
    code, error = _terminal(repo, batch + " " + unknown, b"yes")
    assert code == 2 and unknown in error
    code, declined = _terminal(repo, batch, b"no")
    assert code == 3 and "No approval was recorded." in declined
    assert declined.count("binary.not_allowed") == 30
    assert "Approved " not in repo.cli("status")
    code, prompt = _terminal(repo, batch, b"yes")
    assert code == 0 and prompt.count("Type yes") == 1
    assert prompt.count("binary.not_allowed") == 30 and all(
        name in prompt for name in files
    )
    repo.cli("scan", "--staged")
    assert unknown in repo.cli("revoke", *ids, unknown, ok=2)
    assert repo.cli("status").count("Approved ") == 30
    repo.cli("revoke", *ids)
    assert _pending(repo) == 0
    assert "10 more" in repo.cli("scan", "--staged", ok=3)


def test_priority_and_push_range_cover_outgoing_tip(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.names()
    repo.add("base", "safe")
    repo.commit()
    base = repo.git("rev-parse", "HEAD")
    repo.git("remote", "add", "example", "local")
    repo.cli("protect")
    files = [f"{i:02}.pdf" for i in range(24)]
    for name in files:
        (repo.root / name).write_text("%PDF-1.6\n%%EOF\n")
    repo.git("add", "--", *files)
    repo.add("z", TERM + "\n" + key())
    repo.git("commit", "--no-verify", "-qm", "example")
    tip = repo.git("rev-parse", "HEAD")
    repo.git("switch", "--detach", base)
    raw = f"refs/heads/main {tip} refs/heads/main {base}\n".encode()
    report = repo.cli("_hook", "pre-push", "example", "local", data=raw, ok=3)
    assert "denylist:L1" in report and "token.github" in report
    assert report.index("token.github") < report.index("binary.not_allowed")
    assert "6 more in 6 files" in report
    assert f"harness leak scan --range {base}..{tip} --all" in report
    assert _pending(repo) == 20
    full = repo.cli("scan", "--range", f"{base}..{tip}", "--all", ok=3)
    assert len(_approval_ids(full)) == 26 and " more in " not in full
    assert key() not in full and TERM not in full


def test_unknown_batch_id_rejects_all_without_a_terminal(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    repo.add("one", key())
    out = repo.cli("scan", "--staged", ok=3)
    known = out.split("harness leak approve ", 1)[1].split()[0]
    unknown = "a" * 16 if known != "a" * 16 else "b" * 16
    assert unknown in repo.cli("approve", known, unknown, ok=2)
    assert _terminal(repo, known, b"yes")[0] == 0
    assert unknown in repo.cli("revoke", known, unknown, ok=2)
    assert known in repo.cli("status")


def test_message_report_supports_all(repo: Repo) -> None:
    path = repo.root / "example.txt"
    path.write_text("".join(key(i) + "\n" for i in range(25)))
    short = repo.cli("scan", "--message", "example.txt", ok=3)
    assert "5 more in 1 file" in short and "--all" in short
    full = repo.cli("scan", "--message", "example.txt", "--all", ok=3)
    assert full.count("token.github") == 25
    assert key(1) not in full


def test_product_commit_all_note_kinds_and_mixed_refusal(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.env["USER"] = "example-login"
    repo.cli("protect")
    for path in ("a", "b"):
        repo.add(path, "\n".join(_note_values().values()) + "\n")
    repo.add("important", key())
    first = repo.git("commit", "-qm", "example", ok=1)
    assert "token.github" in first
    assert len(_approval_ids(first)) == _pending(repo) == 1
    repo.add("important", "safe")
    report = repo.git("commit", "-qm", "example")
    assert len(report.splitlines()) == 5
    for rule in _note_values():
        assert report.count(rule) == 1


def test_clean_path_hook_commands_work_in_the_project(repo: Repo) -> None:
    import shlex
    import shutil

    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    git = shutil.which("git")
    assert git
    repo.env["PATH"] = os.pathsep.join((str(Path(git).parent), os.defpath))
    assert not shutil.which("harness", path=repo.env["PATH"])
    repo.add("log", "".join(key(i) + "\n" for i in range(23)))
    out = repo.git("commit", "-qm", "example", ok=1)
    commands = [
        line.rsplit("run ", 1)[1]
        for line in out.splitlines()
        if "run " in line and " leak " in line
    ]
    assert len(commands) == 2
    # CI can put the executable under another user's private home path.
    # In that case the printed guide must supply the PATH setup instead.
    setup = "For PATH setup see docs/protect-a-repository.md" in out
    if setup:
        directory = Path(sys.executable).parent
        assert str(directory) not in out
        repo.env["PATH"] = str(directory) + os.pathsep + repo.env["PATH"]
    for cmd in commands:
        argv = shlex.split(cmd)
        assert setup or Path(argv[0]).is_absolute()
        assert "command not found" not in repo.call(["/bin/sh", "-c", cmd], ok=3)[1]
    assert _pending(repo) == 23
    repo.cli("unprotect")
    assert _pending(repo) == 23


def test_message_overflow_does_not_send_people_to_the_index(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.cli("protect")
    repo.add("note", "safe")
    report = repo.git("commit", "-qm", "\n".join(key(i) for i in range(23)), ok=1)
    assert "--message" in report and "--all" in report
    assert "--staged" not in report
    command = next(
        line.rsplit("run ", 1)[1] for line in report.splitlines() if "--all" in line
    )
    assert repo.call(["/bin/sh", "-c", command], ok=3)[1].count("token.github") == 23


def test_mixed_commit_limits_the_whole_report(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.env["USER"] = "example-login"
    repo.cli("protect")
    repo.add("one", "\n".join([*(key(i) for i in range(22)), *_note_values().values()]))
    out = repo.git("commit", "-qm", "example", ok=1)
    assert out.count("token.github") == 20
    assert len(out.splitlines()) == 22 and "7 more in 1 file" in out


@pytest.mark.parametrize("suffix", ["template", "defaults", "dist"])
def test_product_template_checks_contents(repo: Repo, suffix: str) -> None:
    from harness_core.leak import Ruleset

    path = ".env." + suffix
    assert Ruleset.local().path_hits(path) == ["file.env"]
    repo.add(path, "PORT=8080")
    repo.cli("scan", "--staged")
    repo.add(path, "TOKEN=" + key())
    result = repo.cli("scan", "--staged", ok=3)
    assert "token.github" in result and "file.env" not in result and key() not in result


def test_unreadable_old_archive_preserves_current_refusal(repo: Repo) -> None:
    from zipfile import ZipFile

    _strict_checkout(repo)
    repo.add("leak-allow-binary", "old.zip sample\n")
    path = repo.root / "old.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr("a.txt", "example")
    data = bytearray(path.read_bytes())
    data[6] |= 1
    data[data.rindex(b"PK\x01\x02") + 8] |= 1
    path.write_bytes(data)
    repo.git("add", "--", "old.zip")
    repo.commit()
    assert "scan.encrypted" in repo.cli("scan", "--tree", ok=3)
    repo.names()
    repo.cli("protect")
    repo.git("rm", "old.zip")
    repo.add("note.txt", TERM)
    out = repo.git("commit", "-qm", "replace archive", ok=1)
    assert "denylist:L1" in out and "leak_missing_history" not in out
    assert TERM not in out
    repo.add("note.txt", "clean")
    repo.commit()


def test_old_object_genuinely_missing(repo: Repo) -> None:
    # A clean blob can be answered from the cache populated by protect.
    repo.add("one", key())
    repo.commit()
    repo.names()
    repo.cli("protect")
    oid = repo.git("rev-parse", "HEAD:one")
    repo.add("one", TERM)
    blob = repo.root / ".git/objects" / oid[:2] / oid[2:]
    saved = blob.rename(repo.home / "saved")
    assert "leak_missing_history" in repo.git("commit", "-qm", "update", ok=1)
    saved.rename(blob)
    assert "denylist:L1" in repo.git("commit", "-qm", "update", ok=1)
    repo.add("one", "after")
    repo.commit()


@pytest.mark.parametrize("when", ["before", "after"])
def test_two_push_urls_remember_both_receivers(repo: Repo, when: str) -> None:
    # Each bare destination advertises the same old commit. It contains a
    # finding, so an accidental full walk on a known URL would block here.
    receivers = [repo.home / "one.git", repo.home / "two.git"]
    repo.add("previous", key() if when == "before" else "safe")
    repo.commit()
    repo.git("remote", "add", "origin", str(receivers[0]))
    if when == "after":
        repo.cli("protect")
    for dest in receivers:
        repo.git("init", "--bare", "-q", str(dest))
        repo.git("-C", str(dest), "fetch", "-q", str(repo.root), "main:refs/heads/main")
        repo.git("remote", "set-url", "--add", "--push", "origin", str(dest))
    if when == "before":
        repo.cli("protect")
    for n in range(2):
        repo.add("safe", str(n))
        repo.commit()
        result = repo.git("push", "--dry-run", "origin", "main")
        assert result.count("full history") == int(when == "after" and n == 0)
    # A third receiver still has to see the full history, even if the
    # fetch side's tracking ref covers a deleted private value.
    repo.add("previous", key(2))
    repo.git("commit", "-qm", "local", "--no-verify")
    repo.add("previous", "clean")
    repo.commit()
    repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
    third = repo.home / "three.git"
    repo.git("init", "--bare", "-q", str(third))
    repo.git("remote", "set-url", "--add", "--push", "origin", str(third))
    for dest in receivers:
        repo.git("-C", str(dest), "fetch", "-q", str(repo.root), "main:refs/heads/main")
    out = repo.git("push", "--dry-run", "origin", "main", ok=1)
    assert "full history" in out and "token.github" in out


def test_changed_fetch_cannot_reuse_another_known_receivers_tip(repo: Repo) -> None:
    repo.add("one", key())
    repo.commit()
    repo.add("one", "clean")
    repo.commit()
    repo.git("remote", "add", "origin", "one")
    for address in ("one", "two"):
        repo.git("remote", "set-url", "--add", "--push", "origin", address)
    repo.cli("protect")
    repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
    repo.git("remote", "set-url", "origin", "two")
    tip = repo.git("rev-parse", "HEAD")
    raw = f"HEAD {tip} refs/heads/topic {'0' * len(tip)}\n".encode()
    report = repo.cli("_hook", "pre-push", "origin", "two", data=raw, ok=3)
    assert "token.github" in report


def test_existing_single_address_record_survives_upgrade(repo: Repo) -> None:
    import json

    repo.git("remote", "add", "origin", "old")
    repo.cli("protect")
    path = repo.root / ".git/harness-leak/state.json"
    state = json.loads(path.read_text())
    [(name, [address])] = state["remotes"].items()
    state["remotes"] = {name: address}
    path.write_text(json.dumps(state))
    repo.cli("status")
    repo.git("remote", "set-url", "--add", "--push", "origin", "new")
    repo.cli("protect")
    assert len(json.loads(path.read_text())["remotes"][name]) == 2


@pytest.mark.parametrize("missing", ["folder", "hooks.config", "state.json", "run"])
def test_unprotect_missing_parts_preserves_other_includes(
    repo: Repo, missing: str
) -> None:
    repo.git("config", "--local", "--add", "include.path", "other.config")
    repo.cli("protect")
    folder = repo.root / ".git/harness-leak"
    part = folder if missing == "folder" else folder / missing
    part.rename(repo.home / "saved")
    repo.cli("unprotect")
    repo.cli("unprotect")
    assert repo.git("config", "--local", "--get-all", "include.path") == "other.config"
    assert not part.exists()


def test_tag_message_and_ref_refusals_lead_to_clean_push(repo: Repo) -> None:
    repo.names()
    repo.add("one", "safe")
    repo.commit()
    repo.cli("protect")
    remote = repo.home / "remote.git"
    repo.git("init", "--bare", "-q", str(remote))
    repo.git("tag", "-a", "sample", "-m", TERM)
    tag = ("push", "--dry-run", str(remote), "refs/tags/sample")
    out = repo.git(*tag, ok=1)
    assert "tag message" in out and "out of the file" not in out and TERM not in out
    repo.git("tag", "-d", "sample")
    repo.git("tag", "-a", "sample", "-m", "clean")
    repo.git(*tag)
    out = repo.git(
        "push", "--dry-run", str(remote), "main:refs/heads/acmeexample", ok=1
    )
    assert "branch or tag name" in out and "out of the file" not in out
    repo.git("push", "--dry-run", str(remote), "main:refs/heads/example")


def test_commit_refusals_name_the_affected_part(repo: Repo) -> None:
    repo.names()
    repo.cli("protect")
    repo.add("acmeexample", "safe")
    out = repo.git("commit", "-qm", "safe", ok=1)
    assert "file name" in out
    repo.git("mv", "acmeexample", "safe")
    repo.git("config", "user.name", TERM)
    out = repo.git("commit", "-qm", "safe", ok=1)
    assert "Git identity" in out and "out of the file" not in out
    repo.cli("protect")
    out = repo.git("commit", "-qm", TERM, ok=1)
    assert "commit message" in out and TERM not in out
    repo.commit()


@pytest.mark.parametrize("damage", ["truncated", "missing"])
def test_both_hooks_explain_state_recovery(repo: Repo, damage: str) -> None:
    repo.cli("protect")
    repo.add("one", "safe")
    repo.commit()
    repo.add("two", "safe")
    remote = repo.home / "remote.git"
    repo.git("init", "--bare", "-q", str(remote))
    state = repo.root / ".git/harness-leak/state.json"
    backup = state.rename(repo.home / "saved")
    if damage == "truncated":
        state.write_text("{")
    push = ("push", "--dry-run", str(remote), "main")
    for args in (("commit", "-qm", "safe"), push):
        out = repo.git(*args, ok=1)
        assert "restore" in out.lower() and "harness-leak/state.json" in out
    backup.replace(state)
    repo.commit()
    repo.git(*push)


def test_bad_committed_binary_policy_points_to_working_recovery(repo: Repo) -> None:
    _strict_checkout(repo)
    repo.commit()
    repo.cli("protect")
    repo.add("leak-allow-binary", "# example\nbad\n")
    repo.commit()
    remote = repo.home / "remote.git"
    repo.git("init", "--bare", "-q", str(remote))
    repo.add("one", "safe")
    push = ("push", "--dry-run", str(remote), "HEAD:refs/heads/example")
    for args in (("commit", "-qm", "safe"), push):
        out = repo.git(*args, ok=1)
        assert (
            "committed leak-allow-binary" in out and "line 2" in out and "branch" in out
        )
    repo.git("switch", "-qc", "repaired", "HEAD^")
    repo.add("leak-allow-binary", "# example\nimage.png example\n")
    repo.commit()
    repo.git(*push)


def test_word_boundaries_during_protection(repo: Repo) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.names("Ana\nRaj\nRavi")
    repo.add("analysis", "trajectory gravity Raj_id")
    repo.commit()
    for args in (("protect", "--dry-run"), ("protect",)):
        out = repo.cli(*args)
        assert "Line 2 of your list is already used" in out
        assert "Line 1 of your list" not in out and "Line 3 of your list" not in out
    repo.add("new", "Raj")
    repo.commit("analysis")
    repo.add("note", "getAnaData")
    assert "denylist:L1" in repo.git("commit", "-qm", "change", ok=1)
    repo.add("note", "analysis")
    assert "denylist:L3" in repo.git("commit", "-qm", "Ravi", ok=1)
    repo.add("ana_id", "ordinary")
    assert "denylist:L1" in repo.cli("scan", "--staged", ok=3)
    repo.names("Ana*")
    assert "Line 1 of your list is already used" in repo.cli("protect", "--dry-run")


def test_old_substring_allowance_is_not_a_word_allowance(repo: Repo) -> None:
    from harness_core.leak import registration
    from harness_core.leak.repository import Repository

    repo.names("Ana")
    repo.add("file", "analysis")
    repo.commit()
    target = Repository(repo.root, repo.root / ".git", repo.root / ".git")
    state = registration.State()
    state.terms = [state.evidence().token("literal", "ana")]
    registration.private(target).mkdir(mode=0o700)
    registration.save(target, state)
    repo.add("file", "Ana")
    assert "denylist:L1" in repo.cli("scan", "--staged", ok=3)


def test_star_error_and_strict_word_hint(repo: Repo) -> None:
    repo.names("# note\nac*me")
    repo.add("file", "analysis")
    out = repo.cli("scan", "--staged", ok=1)
    assert "line 2" in out and "star" in out and "ac*me" not in out
    repo.names("Ana")
    _strict_checkout(repo)
    out = repo.cli("scan", "--staged", ok=3)
    assert r"re:\bname\b" in out and "Ana" not in out and "analysis" not in out
