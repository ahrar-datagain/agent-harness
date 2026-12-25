"""Git in a checkout where somebody works starts nothing that is set up there. With the real Git, and with every program
that it has a setting for."""

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from harness_core import calm_git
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
    (("archive", "HEAD"), {"smudge", "process"}),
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
    assert asked == ["ls-files", "config", "status"]
