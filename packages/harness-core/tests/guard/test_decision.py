"""Commands are parser input only. Git creates an empty fixture and local symbolic refs."""

import os
import subprocess
from pathlib import Path

import pytest

from harness_core.guard import decide, decision


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "acme"
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(root)], check=True, timeout=5
    )
    (root / "src").mkdir()
    return root


@pytest.fixture
def shared(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    def keep(_: Path) -> bool:
        return False

    monkeypatch.setattr(decision, "temporary", keep)
    return repo


@pytest.mark.parametrize(
    ("rule", "command"),
    [
        *[
            ("add", "git add " + x)
            for x in (
                "-A",
                "-u",
                "--all",
                "--update",
                ".",
                "./",
                "..",
                "../",
                "../../",
                "./../.",
                "../*",
                ":/",
                "':(top)'",
                "':(top).'",
                "-- .",
                "*",
                "-vA",
                "src .",
                "-- '*'",
            )
        ],
        *[
            ("commit", "git commit " + x)
            for x in (
                "-a",
                "--all",
                "-am x",
                "-va",
                "-m msg -a",
                "-m x -- .",
                "-m x -- ..",
                "-- :/",
                "-- *",
            )
        ],
        *[
            ("checkout", "git checkout " + x)
            for x in (
                ".",
                "-- .",
                "-- *",
                "HEAD -- :/",
                "-- ':(top)'",
                "-f",
                "-fq topic",
                "--force topic",
            )
        ],
        *[
            ("checkout", "git switch " + x)
            for x in ("-f topic", "--force topic", "--discard-changes topic")
        ],
        *[
            ("restore", "git restore " + x)
            for x in (
                ".",
                "-- .",
                "-- *",
                "-SW .",
                "-- ../",
                "--source=HEAD :/",
                "-s main -- .",
                "--staged --worktree .",
            )
        ],
        *[
            ("clean", "git clean " + x)
            for x in (
                "-f",
                "--force",
                "-fdx",
                "-df",
                "-ff",
                "-f .",
                "-f -- ..",
                "-f -- *",
                "-e example -f",
            )
        ],
        *[
            ("stash", "git stash " + x)
            for x in (
                "",
                "push -- src/a.py",
                "save",
                "apply",
                "pop",
                "drop",
                "clear",
                "branch topic",
                "store",
                "export",
                "import",
                "-u",
            )
        ],
        *[
            ("push", "git push " + x)
            for x in (
                "-f",
                "-f origin",
                "--force origin HEAD",
                "--force-with-lease origin main",
                "--force-with-lease=main:abc origin HEAD:main",
                "origin +HEAD:main",
                "-f origin HEAD:refs/heads/main",
                "--mirror",
                "--force --all",
                "--delete origin main",
                "origin :master",
                "origin :refs/heads/main",
                "-d origin topic master",
                "origin topic +main",
                "-f origin :",
                "origin +:",
                "--force-with-lease origin :",
                "--prune origin 'refs/heads/*:refs/heads/*'",
                "origin --prune '*:*'",
                "--prune origin 'refs/heads/*'",
                "--prune origin 'refs/*:refs/*'",
                "--prune --all origin",
                "--branches origin --prune",
            )
        ],
        ("stash", 'git commit -m "fix: stop using `git stash`"'),
        ("commit", r"git commit -m $'it\'s done' -- ."),
        ("add", r"git add $'\x2e'"),
        ("add", r"git add $'\056'"),
        ("add", r"git add $'\u002e'"),
        ("add", r"printf $'it\'s done\n'; git add ."),
        ("add", "cat <(git add .)"),
        ("add", "tee >(git add .)"),
        ("add", "cat < <(git add .)"),
        ("add", "cat <(echo ok) <(cd src && git add .)"),
        ("add", "cat <(cd /tmp); git add ."),
        ("add", "cmds=(git status); git add ."),
        ("add", 'cmds=("$(git add .)")'),
        ("add", "cmds=(<(git add .))"),
        ("reset", "git reset --hard"),
        ("reset", "git reset HEAD --hard"),
        *[
            ("add", x)
            for x in (
                "cd src && git add -A",
                "git -C src add .",
                "cd src && git add ..",
                "git -C src -C .. add -u",
                "A=1 git -c k=v add -u",
                "env FOO=1 /usr/bin/git add .",
                "command git add .",
                "Git add .",
                "GIT add .",
                "command -p /usr/bin/gIt add .",
                "bash -c 'git add .'",
                'sh -lc "git add ."',
                "echo a; git add .",
                "echo ok | git add .",
                "(git add .)",
                "ls\ngit\tadd .",
                "echo $(git add .)",
                'echo "$(git add .)"',
                "git \\\nadd .",
                "git init && git add .",
                "timeout 60 git add -A",
                "timeout -k 5 60 git add -A",
                "/usr/bin/timeout --signal=KILL --kill-after 5s 1m git add .",
                "time git add .",
                "time -p git add .",
                "nice -n 10 git add -A",
                "nice -19 timeout -s TERM 60 git add .",
                "nohup git add -A",
                "case x in x) true;; esac; git add -A",
                "if false; then :; elif git add .; then :; fi",
                "while git add .; do break; done",
                "until git add .; do break; done",
                "cat <<EOF\nexample\nEOF\ngit add .",
                "(cd /tmp); git add .",
                "git add . > /dev/null",
                "git add -- . && true",
            )
        ],
    ],
)
def test_refuse(shared: Path, rule: str, command: str) -> None:
    refusal = decide(command, shared)
    assert refusal is not None and refusal.rule == rule
    assert refusal.root == shared.resolve()


@pytest.mark.parametrize(
    "command",
    [
        "ls",
        "git status",
        "git diff",
        "git log",
        "git show",
        "git add src/a.py",
        "GIT add src/a.py",
        "Git status",
        "echo 'Git add .'",
        "git add ../src",
        "git add ..notes",
        "git add ':(top)src/'",
        "git add :/src",
        "git add --dry-run ..",
        "git add -u -- a",
        "git add -A -- a",
        "git add --all src/",
        "git add -- -A",
        "git add -- 'git reset --hard'",
        "git add --dry-run .",
        "git restore -p .",
        "git add -p .",
        "git add --patch .",
        "git restore --patch .",
        "time -f 'git add -A' echo ok",
        "timeout -k 5 10 echo git add .",
        "sudo git add .",
        "xargs git add .",
        "git commit -m 'fix: stop using `git stash`'",
        "git add -nA",
        "git commit -n -m 'git add -A'",
        "git commit -m 'git reset --hard'",
        r"git commit -m $'it\'s done' -- src/a.py",
        r"git commit -m $'it\'s $(git add .)' -- src/a.py",
        "cmds=(git add .)",
        "cmds+=(git add .)",
        "declare -a cmds=(git reset --hard)",
        "cmds=(git status)",
        "cmds=(git stash); git status",
        "git add <(git status)",
        "git add -A -- <(git status)",
        "cat <(git add -- a)",
        "echo '>(git add .)'",
        'echo "<(git add .)"',
        "cat <(cd /tmp && git add .)",
        "git commit -m-a -- a",
        "git commit --message='-a'",
        "git commit -m .",
        "git commit --dry-run -a",
        "git commit -- a",
        "git reset --soft",
        "git checkout -- src/a.py",
        "git checkout -f src/",
        "cd src && git init -q -b main && git add .",
        "git checkout -f -- a",
        "git checkout HEAD -- a",
        "git restore --staged -- a",
        "git restore src/",
        "git clean -nfd",
        "git clean -f -- build/x",
        "git clean -f src/",
        "git stash list",
        "git stash show -p",
        "git stash create",
        "git push origin main",
        "git push origin :",
        "git push origin 'refs/heads/*:refs/heads/*'",
        "git push --prune origin 'refs/heads/*:refs/heads/topic/*'",
        "git push --prune origin 'refs/tags/*:refs/tags/*'",
        "git push --prune origin main",
        "git push --all origin",
        "git push --branches origin",
        "git push --dry-run --prune --all origin",
        "git push --branches --prune -n origin",
        "if false; then :; elif git add -- file; then :; fi",
        "while git status; do break; done",
        "until git add -- file; do break; done",
        "echo 'while git add .; do break; done'",
        "git push --dry-run --prune origin 'refs/heads/*:refs/heads/*'",
        "git push -n -f origin :",
        "git push -f origin main:topic",
        "git push origin +topic main",
        "git push --force-if-includes origin main",
        "git push -n -f origin main",
        "git push -f origin refs/tags/main",
        "git push --force origin main-fix",
        "git push --force --tags",
        "git push origin +HEAD:topic",
        "git push --delete origin topic",
        "echo 'git reset --hard'",
        "printf '%s' 'a; git add .'",
        "gh pr create --body 'git stash'",
        "cat <<'EOF'\ngit reset --hard\nEOF",
        "cat <<-EOF\n\tgit add -A\n\tEOF\nls",
        "echo ok # git add .",
        "git commit -m \"$(cat <<'EOF'\ngit reset --hard\nEOF\n)\"",
        'd=$(mktemp -d) && cd "$d" && git init -q && git add -A && git commit -qm x',
        "mkdir -p .scratch/x && cd .scratch/x && git init -q && git add .",
        "git -C missing add .",
        'git -C "$d" add .',
        "cd src && git init -q && git add -A",
        "git init src && git -C src add .",
        "git clone example src && git -C src add .",
        "git add '",
        "git -h",
        "git add --help",
        "echo '$(git add -A)'",
        'git --git-dir="$x" add .',
    ],
)
def test_pass(shared: Path, command: str) -> None:
    assert decide(command, str(shared)) is None


def test_arrays_are_data_and_quotes_preserve_literals(shared: Path) -> None:
    from harness_core.guard.shell import calls

    assert not list(calls("cmds=(git status)", shared))
    line = r"git commit -m $'it\'s done\n\\' -- src/a.py"
    assert list(calls(line, shared)) == [
        (shared, ["commit", "-m", "it's done\n\\", "--", "src/a.py"], False)
    ]


@pytest.mark.parametrize(
    "prefix",
    [
        "ionice -c3",
        "ionice -t -c 2 -n 4",
        "ionice --class=idle",
        "/usr/bin/env -u NAME VAR=value",
        "env --unset NAME --",
        "env -iuNAME",
        "command -p",
        "command -p --",
        "nice -n 19 ionice -c3",
        "nice --adjustment=8",
        "timeout --foreground -vk 3s 1m",
        "timeout -k3 -s TERM 20",
        "stdbuf -oL -e 0",
        "stdbuf --input=0 --output L",
        "setsid -fw --",
        "exec -a example",
        "env -u NAME timeout -k 2 10 nice -n 19 ionice -c3 setsid -w stdbuf -oL",
    ],
)
def test_wrapper_options(shared: Path, prefix: str) -> None:
    assert decide(prefix + " git add .", shared)
    assert not decide(prefix + " git add -- src/a.py", shared)
    assert not decide(prefix + " echo git add .", shared)


@pytest.mark.parametrize(
    "prefix",
    [
        "bash -o pipefail -c",
        "bash -c --",
        "bash -O extglob -lc",
        "bash -c -o pipefail",
        "bash --noprofile --rcfile example -c",
        "env -u NAME bash -euo pipefail -c --",
        "sh -ec",
    ],
)
def test_shell_options(shared: Path, prefix: str) -> None:
    assert decide(prefix + ' "git add ."', shared)
    assert not decide(prefix + ' "git add -- a"', shared)
    assert not decide(prefix + ' "echo ok" "git add ."', shared)


@pytest.mark.parametrize(
    "command",
    [
        "env -u git add .",
        "env -C missing git add .",
        "env --chdir=/tmp git add .",
        "env --help git add .",
        "command -v git add .",
        "command -pV git add .",
        "ionice -p 123 git add .",
        "bash -n -c 'git add .'",
        "bash --version -c 'git add .'",
        "bash -- -c 'git add .'",
        "bash example -c 'git add .'",
    ],
)
def test_wrapper_data(shared: Path, command: str) -> None:
    assert not decide(command, shared)


def test_env_directory_is_local_to_the_command(shared: Path) -> None:
    from harness_core.guard.shell import calls

    line = "env -C src git status; env --chdir=src git diff; git add ."
    assert [cwd for cwd, _, _ in calls(line, shared)] == [
        shared / "src",
        shared / "src",
        shared,
    ]


def test_temporary(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TMPDIR", str(repo.parent))
    link = repo.parent / "linked"
    link.symlink_to(repo)
    assert decide("git add .", link) is None
    assert decision.temporary(link)
    assert decision.temporary(Path("/tmp/example"))
    assert not decision.temporary(Path("/example/acme"))


def test_default_and_detached(shared: Path) -> None:
    ref = shared / ".git/refs/remotes/acme/HEAD"
    ref.parent.mkdir(parents=True)
    ref.write_text("ref: refs/remotes/acme/stable\n")
    assert decide("git push acme +HEAD:stable", shared)
    assert decide("git push -f acme main", shared)
    assert decide("git push -f acme master", shared)
    assert not decide("git push -f other stable", shared)
    (shared / ".git/HEAD").write_text("a" * 40 + "\n")
    assert not decide("git push -f origin HEAD", shared)
    assert decide("git push -f origin HEAD:main", shared)
    assert not decide("git add .", shared.parent)


def test_no_git_for_unrelated_or_scoped(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("unnecessary Git probe")

    monkeypatch.setattr(subprocess, "Popen", unexpected)
    assert decide("git commit -m x -- a", shared) is None
    assert decide("git status && git diff", shared) is None


def test_implicit_push(shared: Path) -> None:
    def local(*args: str, data: bytes = b"") -> bytes:
        return subprocess.run(
            [
                "git",
                "-c",
                "user.name=example",
                "-c",
                "user.email=example@users.noreply.github.com",
                *args,
            ],
            cwd=shared,
            input=data,
            check=True,
            capture_output=True,
            timeout=5,
        ).stdout.strip()

    tree = local("mktree")
    oid = local("commit-tree", tree.decode(), "-m", "example").decode()
    local("symbolic-ref", "HEAD", "refs/heads/topic")
    local("update-ref", "refs/heads/topic", oid)
    local("update-ref", "refs/remotes/acme/main", oid)
    local("remote", "add", "acme", "../example")
    local("config", "branch.topic.remote", "acme")
    local("config", "branch.topic.merge", "refs/heads/main")
    local("config", "push.default", "upstream")
    assert (
        local("rev-parse", "--symbolic-full-name", "@{push}")
        == b"refs/remotes/acme/main"
    )
    assert decide("git push --force", shared)
    assert not decide("git push --force acme topic", shared)


def test_linked_checkout(shared: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def linked(_: Path) -> tuple[Path, Path, Path]:
        common = shared / ".git"
        return shared, common / "worktrees" / "example", common

    monkeypatch.setattr(decision, "repository", linked)
    assert decide("git add -A && git commit -am x", shared) is None
    for cmd in ("git restore .", "git stash", "git push -f origin main"):
        assert decide(cmd, shared)
