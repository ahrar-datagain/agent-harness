"""Black-box checks in disposable Git repositories. No network or global config."""

import errno
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

TERM = "acme & example"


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
    assert "one:1:" in push(ok=1)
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


@pytest.mark.parametrize(
    "variable",
    [
        "CLAUDECODE",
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


@pytest.mark.parametrize("since", ["deleted"])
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
    out = repo.git(*push, ok=1)
    assert "two:1:" in out
    assert ("sends every fetch from this address" in out) == (since == "in a mirror")


def test_single_revision_checks_the_root(repo: Repo) -> None:
    repo.add("one", key())
    repo.commit()
    first = repo.git("rev-parse", "HEAD")
    repo.add("one", "clean")
    repo.commit()
    repo.cli("scan", "--range", "HEAD~1..HEAD")
    out = repo.cli("scan", "--range", "HEAD", ok=3)
    assert first[:12] in out and "one:1:" in out and key() not in out


def test_what_a_private_place_has_may_not_go_to_a_public_one(repo: Repo) -> None:
    """Git fetches from the one and pushes to the other."""
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    repo.names()
    repo.add("one", "baseline")
    repo.commit()
    repo.cli("protect")
    repo.add("one", TERM)
    repo.git("commit", "--no-verify", "-qm", "intermediate")
    repo.add("one", "clean")
    repo.commit()
    private, public = (repo.root.parent / name for name in ("private", "public"))
    repo.publish(private, "HEAD:refs/heads/main")
    repo.git("init", "--bare", "-q", str(public))
    repo.git("remote", "add", "example", str(private))
    repo.git("remote", "set-url", "--push", "example", str(public))
    repo.git("fetch", "-q", "example")
    out = repo.git("push", "--dry-run", "example", "main:refs/heads/topic", ok=1)
    assert "denylist:L1" in out and TERM not in out


def _approval_ids(report: str) -> list[str]:
    command = "harness leak approve "
    assert report.count(command) == 1
    return report.strip().splitlines()[-1].split(command)[1].split()


def _pending(repo: Repo) -> int:

    state = repo.root / ".git/harness-leak/state.json"
    return len(json.loads(state.read_bytes())["approvals"])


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
