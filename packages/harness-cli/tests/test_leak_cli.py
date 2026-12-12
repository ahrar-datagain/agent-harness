"""Black-box checks in disposable Git repositories. No network or global config."""

import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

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
    repo.git("rm", "-q", "old")
    repo.add("new", "a\n" + key())
    repo.cli("scan", "--staged")
    repo.commit()
    repo.cli("scan", "--range", "HEAD~1..HEAD")
    repo.cli("scan", "--tree", ok=3)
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
    repo.git("init", "--bare", "-q", str(remote))
    repo.git("remote", "add", "example", str(remote))
    repo.git("update-ref", "refs/remotes/example/main", "HEAD")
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
    repo.git("update-ref", "refs/remotes/example/main", "HEAD")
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
    assert "uv run harness onboard" in out and "git config --local" in out
    repo.cli("protect")
    repo.cli("status")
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


def test_strict_rules_only_committed_allowance(repo: Repo) -> None:
    for marker in (
        "packages/harness-cli/pyproject.toml",
        "packages/harness-core/pyproject.toml",
        "skills/manifest.json",
    ):
        (repo.root / marker).parent.mkdir(parents=True, exist_ok=True)
        repo.add(marker, "example")
    repo.commit()
    repo.add("leak-allow-binary", "example.bin fixture\n")
    repo.add("example.bin", "\0example")
    assert "strict" in repo.cli("scan", "--staged", ok=3)
    repo.git("commit", "-qm", "policy", "--", "leak-allow-binary")
    repo.cli("scan", "--staged")
    repo.add("settings", PRIVATE_ADDRESS)
    assert "strict" in repo.cli("scan", "--staged", ok=3)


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
            [sys.executable, "-m", "harness_cli", "leak", "approve", identifier],
            cwd=repo.root,
            env=repo.env,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        ) as proc:
            os.write(master, answer + b"\n")
            try:
                code = proc.wait(timeout=45)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                raise
            return code, os.read(master, 8192).decode()
    finally:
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
    assert "uv run harness onboard" in out and "git config --local" in out
    repo.git(
        "config",
        "--local",
        "--fixed-value",
        "--unset-all",
        "include.path",
        "harness-leak/hooks.config",
    )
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
    ["CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_THREAD_ID", "CODEX_SHELL"],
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


@pytest.mark.parametrize("old_tip", ["creation", "missing", "available"])
def test_known_receiver_walk_count(
    repo: Repo, old_tip: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k, v in repo.env.items():
        monkeypatch.setenv(k, v)
    from harness_core.leak.registration import State
    from harness_core.leak.repository import Repository
    from harness_core.leak.review import push_selection

    repo.add("one", "base")
    repo.commit()
    base = repo.git("rev-parse", "HEAD")
    repo.git("update-ref", "refs/remotes/example/main", base)
    repo.add("one", "outgoing")
    repo.commit()
    tip = repo.git("rev-parse", "HEAD")
    previous = {
        "creation": "0" * len(tip),
        "missing": "f" * len(tip),
        "available": base,
    }[old_tip]
    payload = f"HEAD {tip} refs/heads/example {previous}\n".encode()
    gitdir = repo.root / ".git"
    source = Repository(repo.root, gitdir, gitdir)
    state = State()
    walk = push_selection(source, "example", payload, True, state, shared=True)
    assert walk.commits == [tip]
    state.remember(source, dict([state.remote("example", "new")]))
    stale = push_selection(source, "example", payload, True, state, shared=True)
    assert stale.commits == ([tip] if old_tip == "available" else [tip, base])
    assert push_selection(
        source, "example", payload, False, state, shared=True
    ).commits == [
        tip,
        base,
    ]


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
def test_receiver_comparison_after_git_rewrites(
    repo: Repo, push: str, same: bool
) -> None:
    if not repo.native():
        repo.cli("protect", ok=3)
        return
    # Remote lookups and hook input only. These URLs are never contacted.
    fetch = "https://example.com:443/acme/example/"
    repo.git("remote", "add", "example", fetch)
    repo.git("config", f"url.{push}.pushInsteadOf", fetch)
    assert repo.git("remote", "get-url", "--push", "example") == push
    repo.add("one", key())
    repo.commit()
    repo.git("update-ref", "refs/remotes/example/main", "HEAD")
    repo.cli("protect")
    repo.add("one", "clean")
    repo.commit()
    tip = repo.git("rev-parse", "HEAD")
    raw = f"HEAD {tip} refs/heads/example {'0' * len(tip)}\n".encode()
    report = repo.cli(
        "_hook", "pre-push", "example", push, data=raw, ok=0 if same else 3
    )
    assert ("token." in report) == (not same)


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
