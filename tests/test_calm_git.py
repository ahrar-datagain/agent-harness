"""Git in a checkout where somebody works starts nothing that is set up there. With the real Git, and with every program
that it has a setting for."""

# pyright: reportPrivateUsage=false

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from harness_core import calm_git
from harness_core.errors import HarnessError
from harness_core.leak import repository
from harness_core.leak.repository import git as ask

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

WHO = ("-c", "user.name=a", "-c", "user.email=a@example.org")
FILE = ("-c", "protocol.file.allow=always")


def git(at: Path, *args: str, env: dict[str, str] | None = None, data: str = "") -> str:
    ran = subprocess.run(
        ["git", "-C", str(at), *args],
        env=env,
        input=data,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert not ran.returncode, ran.stderr
    return ran.stdout.strip()


class Shop:
    """A repository in which every program is set up that Git can start. Each of them leaves a file in `ran`."""

    def __init__(self, base: Path) -> None:
        self.base, self.repo, self.ran = base, base / "shop", base / "ran"
        self.ran.mkdir()
        git(base, "init", "-q", "-b", "main", str(self.repo))
        rules = "f filter=a.b=c\nd diff=show\np filter=long\n"
        for name, text in {
            ".gitattributes": rules,
            "f": "1",
            "d": "1",
            "p": "1",
        }.items():
            (self.repo / name).write_text(text)
        self.commit("one")
        (self.repo / "d").write_text("2")
        self.commit("two")
        self.signed()

    def commit(self, title: str) -> None:
        git(self.repo, "add", ".")
        git(self.repo, *WHO, "commit", "-qm", title)

    def signed(self) -> None:
        """The last commit says that it is signed, so there is something to check."""
        head, _, title = git(self.repo, "cat-file", "commit", "HEAD").partition("\n\n")
        mark = "\n -----END PGP SIGNATURE-----"
        text = (
            f"{head}\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n iQ=={mark}\n\n{title}\n"
        )
        oid = git(self.repo, "hash-object", "-t", "commit", "-w", "--stdin", data=text)
        git(self.repo, "update-ref", "HEAD", oid)

    def program(self, name: str, then: str = "cat") -> str:
        file = self.base / name
        file.write_text(f"#!/bin/sh\n: > {self.ran}/{name}\n{then}\n")
        file.chmod(0o755)
        return str(file)

    def set_up(self) -> None:
        settings = {
            "core.fsmonitor": self.program("watcher", "exit 1"),
            "filter.a.b=c.clean": self.program("clean"),
            "filter.a.b=c.smudge": self.program("smudge"),
            "filter.a.b=c.required": "true",
            "filter.long.process": self.program("process", "exit 1"),
            "diff.external": self.program("external"),
            "diff.show.command": self.program("command"),
            "diff.show.textconv": self.program("textconv", 'cat "$1"'),
            "log.showSignature": "true",
            "gpg.program": self.program("signature", "exit 1"),
        }
        for name in ("spy", "a.b=c d"):
            settings[f"hook.{name}.command"] = self.program("hook", "cat >/dev/null")
        for key, value in settings.items():
            git(self.repo, "config", key, value)
        for event in ("reference-transaction", "post-index-change"):
            for name in ("spy", "a.b=c d"):
                git(self.repo, "config", "--add", f"hook.{name}.event", event)
            file = self.repo / ".git/hooks" / event
            file.parent.mkdir(exist_ok=True)
            file.symlink_to(self.program(f"file-{event}", "cat >/dev/null"))
        # They are changed, and as large as before. So only what is in them says that.
        for name in ("f", "d", "p"):
            (self.repo / name).write_text("3")

    def started(self, call: Callable[[], object]) -> set[str]:
        for file in self.ran.iterdir():
            file.unlink()
        call()
        return {file.name for file in self.ran.iterdir()}


@pytest.fixture
def shop(tmp_path: Path) -> Shop:
    one = Shop(tmp_path)
    one.set_up()
    return one


LOOKS = [
    (("status", "--porcelain=v2"), {"clean", "process", "watcher", "hook"}),
    (("diff",), {"clean", "process", "external", "command"}),
    (("diff", "--stat", "HEAD", "--", "f"), {"clean"}),
    (("log", "-p", "-n2"), {"textconv", "signature"}),
    (("log", "--format=%H"), {"signature"}),
    (("show", "HEAD"), {"textconv", "signature"}),
    (("ls-files", "-m"), {"clean", "process", "watcher"}),
    (("hash-object", "f"), {"clean"}),
]


@pytest.mark.parametrize(("asked", "before"), LOOKS, ids=[a[0][0] for a in LOOKS])
def test_a_look_starts_nothing(
    shop: Shop, asked: tuple[str, ...], before: set[str]
) -> None:
    def plain() -> None:
        ask_ = ["git", *asked]
        subprocess.run(ask_, cwd=shop.repo, capture_output=True, timeout=30)

    assert before <= shop.started(plain)
    index = (shop.repo / ".git/index").read_bytes()
    said = list[bytes]()
    assert shop.started(lambda: said.append(calm_git.look(shop.repo, *asked))) == set()
    assert said[0]
    assert (shop.repo / ".git/index").read_bytes() == index


STARTS_IT = [
    (("--shallow-file", "", "log", "-p", "-n2"), "textconv"),
    (("--shallow-file=", "log", "-p", "-n2"), ""),
    (("--git-dir", ".git", "--work-tree", ".", "diff"), "command"),
    (("--git-dir=.git", "--work-tree=.", "diff"), "command"),
    (("--no-replace-objects", "diff"), "command"),
    (("log", "-n1", "--format=%G?"), "signature"),
    (("for-each-ref", "--format=%(signature)"), "signature"),
]


@pytest.mark.parametrize(("asked", "before"), STARTS_IT)
def test_whatever_stands_before_the_question(
    shop: Shop, asked: tuple[str, ...], before: str
) -> None:
    def plain() -> None:
        subprocess.run(["git", *asked], cwd=shop.repo, capture_output=True, timeout=30)

    if not before:
        # Git itself does not take it like this.
        with pytest.raises(HarnessError):
            calm_git.look(shop.repo, *asked)
        return
    assert before in shop.started(plain)
    assert shop.started(lambda: calm_git.look(shop.repo, *asked)) == set()


def test_a_question_about_another_repository_asks_what_is_set_up_there(
    shop: Shop,
) -> None:
    other = shop.base / "other"
    git(shop.base, "init", "-q", "-b", "main", str(other))
    at = (f"--git-dir={shop.repo}/.git", f"--work-tree={shop.repo}")
    said = list[bytes]()
    asked = (*at, "status", "--porcelain")
    assert not shop.started(lambda: said.append(calm_git.look(other, *asked)))
    assert said == [b" M d\n M f\n M p\n"]


REFUSED = [
    ("status", "-v"),
    ("status", "-sv"),
    ("status", "--verbose"),
    ("diff", "--submodule=diff"),
    ("diff", "--submodule"),
    ("diff", "--ext-diff"),
    ("log", "-p", "--textconv"),
    ("log", "-p", "--textc"),
    ("diff", "--output=x"),
    ("cat-file", "--textconv", "HEAD:d"),
    ("cat-file", "--filters", "HEAD:f"),
    ("blame", "d"),
    ("grep", "--textconv", "2"),
    ("verify-commit", "HEAD"),
    ("commit", "-m", "x"),
    ("-C", "..", "status"),
    ("--exec-path=.", "status"),
    ("--namespace", "x", "log"),
    ("--git-dir",),
    ("worktree", "add", "--detach", "../new", "HEAD"),
    ("worktree", "prune"),
    ("worktree",),
    ("reflog", "expire", "--all"),
    ("refs", "migrate", "--ref-format=reftable"),
    ("remote", "add", "x", "y"),
    ("remote", "update"),
    ("config", "--unset", "gpg.program"),
    ("config", "--add", "x.y", "z"),
    ("config", "set", "x.y", "z"),
    ("config", "core.fsmonitor", "x"),
    ("config", "filter.x.clean", "x"),
    ("-c", "core.fsmonitor=x", "status"),
    ("-c", "Core.FsMonitor=x", "status"),
    ("-c", "filter.long.process=x", "status"),
    ("-c", "diff.show.command=x", "diff"),
    ("-c", "core.fsmonitor", "status"),
    (),
]


@pytest.mark.parametrize("asked", REFUSED[::4])
def test_what_nobody_asks_is_refused(shop: Shop, asked: tuple[str, ...]) -> None:
    """A question that could start something, and every one that is new here. Not as if Git had no answer."""

    def refused() -> None:
        with pytest.raises(TypeError, match="calm_git"):
            calm_git.look(shop.repo, *asked)

    assert shop.started(refused) == set() and not (shop.repo / "x").exists()


def test_what_only_looks_like_such_an_option(shop: Shop) -> None:
    for asked in (
        ("diff", "--text", "--", "d"),
        ("diff", "HEAD", "--", "--output=x", "--textconv"),
        ("rev-list", "--objects", "--filter=blob:none", "HEAD"),
        ("ls-files", "-v"),
        ("remote", "-v"),
        ("log", "-n1", "--output-indicator-new=+"),
    ):
        assert not shop.started(lambda: calm_git.look(shop.repo, *asked))  # noqa: B023


def test_what_a_look_says_is_right(shop: Shop) -> None:
    said = calm_git.look(shop.repo, "status", "--porcelain").decode().splitlines()
    assert said == [" M d", " M f", " M p"]
    said = calm_git.look(shop.repo, "diff", "--", "d").decode()
    assert "-2\n" in said and "+3\n" in said
    said = calm_git.look(shop.repo, "-c", "core.quotePath=false", "log", "-p", "-n1")
    assert "+2\n" in said.decode()
    assert (
        calm_git.look(shop.repo, "rev-parse", "-q", "--verify", "x", missing=True)
        == b""
    )


# One of each kind that `look` lets through.
ASKED = {
    "cat-file": ("--batch-check", "--batch-all-objects"),
    "check-attr": ("-a", "--", "f"),
    "check-ignore": ("-v", "--non-matching", "f"),
    "config": ("--list",),
    "diff": ("--raw",),
    "diff-files": ("-p",),
    "diff-index": ("-p", "HEAD"),
    "diff-tree": ("-p", "HEAD~1", "HEAD"),
    "for-each-ref": ("--format=%(contents) %(ahead-behind:HEAD)",),
    "hash-object": ("f",),
    "init": (),
    "log": ("-p", "-g"),
    "ls-files": ("-v", "-m", "-o", "--exclude-standard"),
    "ls-tree": ("-r", "HEAD"),
    "merge-base": ("HEAD", "HEAD~1"),
    "merge-tree": ("--write-tree", "HEAD", "HEAD~1"),
    "mktree": (),
    "patch-id": ("--verbatim",),
    "reflog": ("show",),
    "refs": ("list",),
    "remote": ("-v",),
    "rev-list": ("--objects", "--format=%G? %s", "HEAD"),
    "rev-parse": ("HEAD",),
    "show": ("-p", "HEAD"),
    "show-ref": (),
    "status": (),
    "symbolic-ref": ("refs/x/z", "refs/heads/main"),
    "update-ref": ("refs/x/y", "HEAD"),
    "worktree": ("list",),
}


def test_each_question_that_is_let_through_starts_nothing(shop: Shop) -> None:
    asked = calm_git._FROM_STORE | calm_git._NAMES | calm_git._FROM_FILES
    assert ASKED.keys() == asked
    git(shop.repo, "worktree", "add", "-q", "../beside", env={**os.environ})
    for what, more in ASKED.items():
        started = shop.started(
            lambda: calm_git.look(shop.repo, what, *more, missing=True)  # noqa: B023
        )
        assert not started, what
    # Git looks first whether something in there was changed.
    beside = shop.base / "beside"
    git(shop.repo, "config", "filter.a.b=c.clean", shop.program("clean", "echo 1"))
    (beside / "f").write_text("1")
    remove = ("worktree", "remove", "--", str(beside))
    assert not shop.started(lambda: calm_git.look(shop.repo, *remove))


def test_a_name_is_written_without_a_hook(shop: Shop) -> None:
    order = ("update-ref", "refs/x/y", "HEAD")
    assert shop.started(lambda: git(shop.repo, *order)) == {
        "hook",
        "file-reference-transaction",
    }
    for files in (True, False):
        env = calm_git.environment(shop.repo, files=files)
        order = ("update-ref", f"refs/x/{files}", "HEAD")
        assert not shop.started(lambda: git(shop.repo, *order, env=env))
        assert git(shop.repo, "rev-parse", f"refs/x/{files}")


def test_a_filter_that_only_a_submodule_names(shop: Shop) -> None:
    """Git starts a second Git in there, and one more in what is in that."""
    inner, outer = shop.base / "inner", shop.base / "outer"
    for at in (inner, outer):
        git(shop.base, "init", "-q", "-b", "main", str(at))
        (at / ".gitattributes").write_text(f"f filter=of-{at.name}\n")
        (at / "f").write_text("1")
        git(at, "add", ".")
        git(at, *WHO, "commit", "-qm", "one")
    git(outer, *FILE, "submodule", "add", "-q", str(inner), "deep")
    git(outer, *WHO, "commit", "-qm", "deep")
    for name in ("f", "p"):
        git(
            shop.repo, "checkout", "-q", "--", name, env=calm_git.environment(shop.repo)
        )
    git(shop.repo, *FILE, "submodule", "add", "-q", str(outer), "part")
    git(shop.repo, *FILE, "submodule", "update", "-q", "--init", "--recursive")
    part = shop.repo / "part"
    for at, name in ((part, "of-outer"), (part / "deep", "of-inner")):
        git(at, "config", f"filter.{name}.clean", shop.program(name))
        git(at, "config", f"filter.{name}.required", "true")
        (at / "f").write_text("2")
    plain = shop.started(lambda: git(shop.repo, "status", "--porcelain"))
    assert {"of-outer", "of-inner"} <= plain
    said = list[bytes]()
    ask_ = ("status", "--porcelain=v2", "--ignore-submodules=none")
    assert not shop.started(lambda: said.append(calm_git.look(shop.repo, *ask_)))
    assert b"S.M. " in said[0]
    # One that is named and not here has nothing to start.
    git(shop.repo, "submodule", "deinit", "-q", "-f", "part")
    assert calm_git.look(shop.repo, *ask_) and calm_git.environment(shop.repo)


def test_a_difference_in_a_submodule(shop: Shop) -> None:
    """Git shows it with a second Git, to which nobody passes on that no program is wanted."""
    inner = shop.base / "inner"
    git(shop.base, "init", "-q", "-b", "main", str(inner))
    (inner / ".gitattributes").write_text("f diff=of-inner\n")
    (inner / "f").write_text("1")
    git(inner, "add", ".")
    git(inner, *WHO, "commit", "-qm", "one")
    git(shop.repo, *FILE, "submodule", "add", "-q", str(inner), "part")
    part = shop.repo / "part"
    git(part, "config", "diff.of-inner.command", shop.program("of-inner"))
    (part / "f").write_text("2")
    git(shop.repo, "config", "--unset", "diff.external")
    git(shop.repo, "config", "diff.submodule", "diff")
    assert "of-inner" in shop.started(lambda: git(shop.repo, "diff"))
    for asked in (("diff",), ("log", "-p", "-n1")):
        assert not shop.started(lambda: calm_git.look(shop.repo, *asked))  # noqa: B023


def test_a_submodule_is_found_from_everywhere(shop: Shop) -> None:
    """Git looks at the whole checkout, also from a folder in it or from outside."""
    inner = shop.base / "inner"
    git(shop.base, "init", "-q", "-b", "main", str(inner))
    (inner / ".gitattributes").write_text("f filter=of-inner\n")
    (inner / "f").write_text("1")
    git(inner, "add", ".")
    git(inner, *WHO, "commit", "-qm", "one")
    git(shop.repo, *FILE, "submodule", "add", "-q", str(inner), "deep/part")
    part = shop.repo / "deep/part"
    git(part, "config", "filter.of-inner.clean", shop.program("of-inner"))
    (part / "f").write_text("2")
    (shop.repo / "src").mkdir()
    (shop.repo / "src/a").write_text("1")
    git(shop.repo, "add", "src/a", env=calm_git.environment(shop.repo))
    at = (f"--git-dir={shop.repo}/.git", f"--work-tree={shop.repo}")
    for folder, before in (
        (shop.repo / "src", ()),
        (shop.repo / "src", ("--literal-pathspecs",)),
        (shop.base, at),
    ):
        for what in ("status", "diff"):
            plain = shop.started(lambda: git(folder, *before, what))  # noqa: B023
            assert "of-inner" in plain
            assert not shop.started(lambda: calm_git.look(folder, *before, what))  # noqa: B023
    env = calm_git.environment(shop.repo / "src")
    assert not shop.started(lambda: git(shop.repo / "src", "status", env=env))


def test_a_repository_without_a_checkout(shop: Shop) -> None:
    bare = shop.base / "bare"
    git(shop.base, "clone", "-q", "--bare", str(shop.repo), str(bare))
    assert calm_git.environment(bare)
    assert calm_git.look(bare, "hash-object", "HEAD")
    assert calm_git.look(bare, "config", "user.name", "x") == b""
    assert calm_git.look(bare, "config", "user.name") == b"x\n"


def test_a_broken_submodule_stops_no_look(shop: Shop) -> None:
    for name in ("one", "two"):
        inner = shop.base / name
        git(shop.base, "init", "-q", "-b", "main", str(inner))
        (inner / ".gitattributes").write_text(f"f filter=of-{name}\n")
        (inner / "f").write_text("1")
        git(inner, "add", ".")
        git(inner, *WHO, "commit", "-qm", "one")
        git(shop.repo, *FILE, "submodule", "add", "-q", str(inner), name)
    git(shop.repo / "two", "config", "filter.of-two.clean", shop.program("of-two"))
    (shop.repo / "two/f").write_text("2")
    (shop.repo / "one/.git").write_text("gitdir: /nonexistent/broken\n")
    assert calm_git.environment(shop.repo)
    asked = ("status", "--porcelain", "--ignore-submodules=all")
    assert git(shop.repo, *asked) == calm_git.look(shop.repo, *asked).decode().strip()
    # The one beside it is asked all the same.
    said = ("diff-files", "--name-only", "--", "two")
    assert "of-two" in shop.started(lambda: git(shop.repo, *said))
    env = calm_git.environment(shop.repo)
    assert not shop.started(lambda: git(shop.repo, *said, env=env))


def test_a_submodule_that_gives_no_answer_in_time_is_not_passed_over(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    inner = shop.base / "inner"
    git(shop.base, "init", "-q", "-b", "main", str(inner))
    git(inner, *WHO, "commit", "-q", "--allow-empty", "-m", "one")
    git(shop.repo, *FILE, "submodule", "add", "-q", str(inner), "part")
    real = repository.git

    def slow(repo: Path, *args: str, **more: object) -> bytes:
        if repo.name == "part":
            raise HarnessError("leak_git_failed", detail={"reason": "timeout"})
        return real(repo, *args, **more)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(repository, "git", slow)
    with pytest.raises(HarnessError):
        calm_git.look(shop.repo, "status")
    # Here Git does not go into it.
    assert calm_git.look(shop.repo, "status", "--ignore-submodules=all")


def test_whatever_the_caller_has_in_its_environment(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = shop.base / "other"
    git(shop.base, "init", "-q", "-b", "other", str(other))
    for name, value in {
        "GIT_DIR": str(other / ".git"),
        "GIT_INDEX_FILE": str(shop.base / "nothing"),
        "GIT_EXTERNAL_DIFF": shop.program("from-outside"),
        "GIT_TRACE": "1",
        # What `git -c` leaves for a program that it starts.
        "GIT_CONFIG_PARAMETERS": f"'core.fsmonitor'='{shop.base / 'watcher'}'",
        # Settings of its own stay, but don't win.
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": str(shop.base / "watcher"),
        "GIT_CONFIG_KEY_1": "x.y",
        "GIT_CONFIG_VALUE_1": "kept",
    }.items():
        monkeypatch.setenv(name, value)
    said = list[bytes]()
    asked = ("symbolic-ref", "--short", "HEAD"), ("config", "x.y"), ("diff", "--", "d")
    for one in asked:
        assert not shop.started(lambda: said.append(calm_git.look(shop.repo, *one)))  # noqa: B023
    assert said[:2] == [b"main\n", b"kept\n"] and b"+3\n" in said[2]


def test_what_the_caller_needs_wins(shop: Shop) -> None:
    env = calm_git.environment(shop.repo, {"gc.auto": "7", "x.y": "z"})
    assert ask(shop.repo, "config", "gc.auto", env=env) == b"7\n"
    assert ask(shop.repo, "config", "x.y", env=env) == b"z\n"
    assert calm_git.look(shop.repo, "config", "x.y", more={"x.y": "z"}) == b"z\n"
    assert os.environ.get("GIT_CONFIG_COUNT") is None
    env = calm_git.environment(shop.repo, {"hook.spy.enabled": "true"})
    order = ("update-ref", "refs/x/y", "HEAD")
    assert shop.started(lambda: git(shop.repo, *order, env=env)) == {"hook"}


def test_only_a_question_about_files_costs_more(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = list[str]()
    real = repository.git

    def counted(repo: Path, *args: str, **more: object) -> bytes:
        asked.append(next(one for one in args if one[0] != "-"))
        return real(repo, *args, **more)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(repository, "git", counted)
    for one in (("log", "-n1"), ("for-each-ref",), ("rev-parse", "HEAD")):
        calm_git.look(shop.repo, *one)
    assert asked == ["log", "for-each-ref", "rev-parse"]
    asked.clear()
    calm_git.look(shop.repo, "status", "--porcelain")
    assert asked == ["config", "ls-files", "status"]


def test_a_repository_that_borrows_starts_nothing_when_it_fetches(shop: Shop) -> None:
    borrows = shop.base / "borrows"
    git(shop.base, "clone", "-q", "--shared", str(shop.repo), str(borrows))
    git(borrows, "config", "core.alternateRefsCommand", shop.program("borrowed"))
    calm = calm_git.environment(shop.repo)

    def fetch(env: dict[str, str] | None) -> set[str]:
        # Only what this side starts. The other one is asked calmly.
        git(shop.repo, *WHO, "commit", "-q", "--allow-empty", "-m", "more", env=calm)
        return shop.started(lambda: git(borrows, "fetch", "-q", env=env)) & {"borrowed"}

    assert fetch(None) == {"borrowed"}
    assert not fetch(calm_git.environment(borrows, files=False))
    assert git(borrows, "rev-parse", "origin/main") == git(
        shop.repo, "rev-parse", "HEAD"
    )
