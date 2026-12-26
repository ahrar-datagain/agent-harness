"""What counts as unfinished work, and that whoever has only what is written down of it gets every file back."""

import os
import random
import subprocess
from pathlib import Path

import pytest

SERVER = "https://git.example/team/shop.git"


def skip_copy_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real syncfs would wait for every writer on the test filesystem."""

    def no_sync(_root: Path) -> None:
        pass

    monkeypatch.setattr("harness_core.copies._on_disk", no_sync)


class Repo:
    def __init__(self, at: Path) -> None:
        self.at = at
        self.clock = 1_700_000_000
        at.mkdir(parents=True)
        self("init", "-q", "-b", "main")
        self("config", "user.name", "Somebody")
        self("config", "user.email", "somebody@example.com")

    def __call__(self, *args: str, at: Path | None = None, fine: bool = False) -> str:
        self.clock += 10
        when = f"@{self.clock} +0000"
        env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        done = subprocess.run(
            ["git", *args], cwd=at or self.at, env=env, capture_output=True
        )
        assert fine or not done.returncode, done.stderr
        return os.fsdecode(done.stdout).strip()

    def write(self, path: str, text: str | bytes, at: Path | None = None) -> None:
        file = (at or self.at) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(text.encode() if isinstance(text, str) else text)

    def commit(self, path: str, text: str | bytes, at: Path | None = None) -> str:
        self.write(path, text, at)
        self("add", "--", path, at=at)
        self("commit", "-q", "-m", f"change {path}", at=at)
        return self("rev-parse", "HEAD", at=at)

    def published(self, commit: str = "HEAD", name: str = "origin/main") -> None:
        self("update-ref", f"refs/remotes/{name}", commit)

    def branch(self, name: str, at: str = "main") -> Path:
        folder = self.at.parent / name.replace("/", "-")
        self("worktree", "add", "-q", "-b", name, str(folder), at)
        return folder


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    made = Repo(tmp_path / "shop")
    made("remote", "add", "origin", SERVER)
    made.commit("app.py", "one\ntwo\nthree\n")
    made.published()
    return made


# ---- What changed ----------------------------------------------------------------------------------------------------------

ODD = [
    "a b.py",
    "ü.py",
    'q"uote\\.py',
    "two\nlines.py",
    "tab\t.py",
    "dir/@@ -1 +1 @@.py",
]
TEXTS = [
    "",
    "x",
    "x\n",
    "one\ntwo\n",
    "one\ntwo\nthree",
    "--- a\n+++ b\n@@ -1 +1 @@\ndiff --git a/x b/x\n",
    "deadbeef cafe\n:100644\n\n\n",
    "a\r\nb\r\n",
    "\\ No newline at end of file\n",
    "\n",
]


def change(repo: Repo, rnd: random.Random, at: Path) -> None:
    for path in rnd.sample([*ODD, "app.py", "x.py", "y.py"], 3):
        file = at / path
        file.parent.mkdir(exist_ok=True)
        how = rnd.randrange(6)
        if file.is_symlink() or file.exists():
            if how == 0:
                file.unlink()
                continue
            if how == 1 and not file.is_symlink():
                file.chmod(0o755 if not os.access(file, os.X_OK) else 0o644)
                continue
            if file.is_symlink() or how == 2:
                file.unlink()
        if how == 2:
            file.symlink_to("app.py")
        else:
            data = rnd.choice(TEXTS).encode()
            file.write_bytes(
                data + b"\0\xff" if how == 3 else data * rnd.randrange(1, 4)
            )
    repo("add", "-A", at=at)
    repo("commit", "-q", "--allow-empty", "-m", f"m {rnd.random()}", at=at)
