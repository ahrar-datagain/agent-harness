"""What a reader gets to see of a change, with invented repositories. A reader takes what they are shown for all there is."""

import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import change_shown, leak, own_changes
from harness_core.errors import HarnessError
from harness_core.leak import repository

pytestmark = pytest.mark.usefixtures("isolated_agent_environment", "review_catalog")

LONG = "".join(f"row{n} = {n}\n" for n in range(200))
TOKEN = "ghp_" + "0123456789abcdef" * 2 + "0123"
ROOM = 24_000


def mine(word: str) -> str:
    """The long file with one other row, far from its beginning."""
    return LONG.replace("row150 = 150", f"row150 = '{word}'")


def git(at: Path, *args: str) -> str:
    who = "-c", "user.name=A", "-c", "user.email=a@example.com"
    done = subprocess.run(
        ["git", *who, *args], cwd=at, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def commits(at: Path, **contents: str) -> str:
    """Write these files, commit them, and say which commit that is. `__` in a name stands for a full stop."""
    names = {name.replace("__", "."): text for name, text in contents.items()}
    for name, text in names.items():
        (at / name).write_text(text)
    git(at, "add", "--", *names)
    git(at, "commit", "-q", "-m", f"Change {', '.join(names)}")
    return git(at, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A checkout with a published line, and a branch on which nothing has happened yet."""
    server, at = tmp_path / "server", tmp_path / "project"
    server.mkdir()
    git(server, "init", "-q", "-b", "main")
    commits(server, app__py=LONG, other__py="one = 1\n", words__md="Words\n")
    git(tmp_path, "clone", "-q", str(server), str(at))
    git(at, "switch", "-q", "-c", "orders")
    return at


def shown(repo: Path, *names: str, **more: Any) -> tuple[str, str]:
    change = change_shown.shown(repo, names, more.pop("room", ROOM), **more)
    return change.text, "\n".join(change.about)


def consult(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> dict[str, Any]:  # fmt: skip
    asked = "consult", "--workspace", str(repo), "--author-provider", "codex", "--json"
    capsys.readouterr()
    harness_cli.main([*asked, *args])
    return json.loads(capsys.readouterr().out)


def test_a_committed_change_is_shown_as_a_difference(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = git(repo, "rev-parse", "HEAD")
    commits(repo, app__py=mine("changed"))
    brief = consult(repo, capsys, "app.py")["brief"]
    assert "-row150 = 150\n+row150 = 'changed'\n" in brief
    # Not the file from its beginning, and not as if it were new.
    assert "row0 = 0" not in brief and "new file" not in brief
    assert (
        f"What is shown: everything since `{base[:12]}`, where `orders` began, committed or not."
        in brief
    )
    # The same through the other command.
    harness_cli.main(
        ["land-check", "--workspace", str(repo), "--review-packet", "app.py"]
    )
    assert "+row150 = 'changed'\n" in capsys.readouterr().out


def test_what_is_open_does_not_hide_what_is_committed(repo: Path) -> None:
    commits(repo, app__py=mine("committed"))
    commits(repo, app__py=mine("and once more"))
    (repo / "other.py").write_text("one = 'open'\n")
    (repo / "fresh.py").write_text("fresh = 1\n\n")
    text, about = shown(repo, "app.py", "other.py", "fresh.py", "words.md", "gone.py")
    assert (
        "-row150 = 150\n+row150 = 'and once more'\n" in text
        and "committed'" not in text
    )
    assert "+one = 'open'\n" in text
    assert "new file, not committed\n--- /dev/null\n+++ b/fresh.py\n@@ -0,0 +1,2 @@\n+fresh = 1\n+\n" in text  # fmt: skip
    assert "- No difference: `words.md`." in about and "- Not there: `gone.py`." in about  # fmt: skip


def test_what_others_published_meanwhile_is_no_part_of_it(repo: Path) -> None:
    server = repo.parent / "server"
    commits(repo, app__py=mine("mine"))
    commits(server, other__py="theirs = 1\n")
    git(repo, "fetch", "-q")
    text, about = shown(repo, "app.py", "other.py")
    assert "'mine'" in text and "theirs" not in text
    assert "- No difference: `other.py`." in about


def test_what_has_no_room_is_named_with_the_way_to_it(repo: Path) -> None:
    commits(repo, app__py=LONG.replace("row", "line"), other__py="one = 2\n")
    (repo / "fresh.py").write_text(LONG)
    text, about = shown(repo, "app.py", "other.py", "fresh.py", room=600)
    # A smaller file after it still goes in, and none is cut without a word.
    assert "+one = 2\n" in text and "app.py" not in text and len(text) <= 600
    assert "Too long for here, so read them there: `fresh.py`." in about
    way = re.search(r"no room for it: `app\.py`\. `(.+)` shows it\.", about)
    assert way
    out = subprocess.run(shlex.split(way[1]), cwd=repo, capture_output=True, text=True)
    assert "+line150 = 150\n" in out.stdout and "other.py" not in out.stdout


def test_the_beginning_of_a_file_says_that_it_is_one(repo: Path) -> None:
    commits(repo, app__py=LONG.replace("row", "line"))
    text, about = shown(repo, "app.py", room=600)
    assert text.startswith("diff --git a/app.py b/app.py\n") and len(text) <= 600
    assert "- Of `app.py` this is only the beginning. The rest did not fit." in about
    assert shown(repo, "app.py", room=0)[0] == ""


def test_what_is_critical_comes_first(repo: Path) -> None:
    commits(repo, app__py=LONG.replace("row", "line"), other__py=LONG)
    text, about = shown(repo, "app.py", "other.py", room=4500, first=["other.py"])
    assert "b/other.py" in text and "no room for it: `app.py`" in about


def test_a_secret_that_was_removed_keeps_only_its_file_out(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commits(repo.parent / "server", other__py=f'one = "{TOKEN}"\n')
    git(repo, "pull", "-q", "--rebase", "origin", "main")
    commits(repo, other__py="one = 1\n", app__py=mine("mine"))
    text, about = shown(repo, "app.py", "other.py", rules=leak.Ruleset.local())
    assert "'mine'" in text and TOKEN not in text + about
    assert "in a line that was removed may not leave this machine: `other.py`" in about  # fmt: skip
    # Nobody can repair the old line any more, so it must not hold up the whole reading for good.
    packet = consult(repo, capsys, "app.py", "other.py")
    assert packet["ok"] and "'mine'" in packet["brief"]
    assert TOKEN not in json.dumps(packet)
    # One that is there now does hold it up, as before.
    commits(repo, other__py=f'one = 1\ntwo = "{TOKEN}"\n')
    packet = consult(repo, capsys, "app.py", "other.py")
    assert not packet["ok"] and "'mine'" not in json.dumps(packet)
    assert {hit["path"] for hit in packet["leak_hits"]} == {"other.py"}
    assert TOKEN not in json.dumps(packet)


def test_on_the_line_of_all_somebody_has_to_say_which_commits(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git(repo, "switch", "-q", "main")
    first = commits(repo, app__py=mine("first"))
    commits(repo, other__py="one = 2\n")
    (repo / "words.md").write_text("Open\n")
    text, about = shown(repo, "app.py", "other.py", "words.md")
    assert "+Open" in text and "'first'" not in text and "one = 2" not in text
    assert "On `main` nobody can tell which commits are meant: `harness consult --from COMMIT` says it" in about  # fmt: skip
    names = "app.py", "other.py", "words.md"
    brief = consult(repo, capsys, *names, "--from", f"{first}^")["brief"]
    assert "'first'" in brief and "+one = 2" in brief and "+Open" in brief
    brief = consult(repo, capsys, *names, "--from", first)["brief"]
    assert "'first'" not in brief and "+one = 2" in brief
    refused = consult(repo, capsys, *names, "--from", "nobody")
    assert not refused["ok"] and "No commit here is called nobody." in refused["hint"]
    # An option of Git is no commit.
    with pytest.raises(HarnessError, match="change_since_unknown"):
        shown(repo, "app.py", since="--all")


def test_nothing_published_nothing_committed_and_no_git(tmp_path: Path) -> None:
    at = tmp_path / "new"
    at.mkdir()
    (at / "app.py").write_text("one = 1\n")
    text, about = shown(at, "app.py")
    assert "+one = 1\n" in text and "Git can't say what was changed" in about
    # Nobody knows whether it is new.
    assert "the whole file as it is now" in text and "new file" not in text
    git(at, "init", "-q", "-b", "trunk")
    text, about = shown(at, "app.py")
    assert "+one = 1\n" in text and "nothing is committed here yet" in about
    commits(at, app__py="one = 2\n")
    text, about = shown(at, "app.py")
    assert "+one = 2\n" in text and "nothing here is published" in about


def test_a_branch_whose_beginning_nobody_can_say_still_shows_what_is_open(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(*_: Any) -> Any:
        raise HarnessError("line_unreadable")

    commits(repo, app__py=mine("committed"))
    (repo / "other.py").write_text("one = 'open'\n")
    monkeypatch.setattr(own_changes, "began", fails)
    text, about = shown(repo, "app.py", "other.py")
    assert text.count("diff --git") == 1 and "+one = 'open'\n" in text
    assert "can't say where the branch began (line_unreadable)" in about


def test_odd_names_and_odd_contents(repo: Path) -> None:
    odd = "a `b`\n```\nc.py"
    (repo / odd).write_text("one = 1\n")
    (repo / "bytes.py").write_bytes(b"one = '\xff'")
    (repo / "zero.py").write_bytes(b"\0")
    (repo / ".env").write_text("NAME=value\n")
    (repo / ".gitignore").write_text("kept.py\n")
    (repo / "kept.py").write_text("kept = 1\n")
    (repo / "way.py").symlink_to("/etc/hostname")
    text, about = shown(repo, ".")
    for row in (text + about).split("\n"):
        assert not row.startswith("```")
    assert "+one = '\ufffd'\n\\ No newline at end of file\n" in text
    assert "`zero.py`, it is no text." in about
    assert ".env" in about and "NAME=value" not in text
    assert "kept" not in text.replace("+kept.py", "")
    text, about = shown(repo, "kept.py", odd)
    assert "Not known to Git, or ignored by it: `kept.py`." in about
    # What a link leads to is not in the repository.
    link, _ = shown(repo, "way.py")
    assert "+/etc/hostname\n" in link
    git(repo, "add", "--", odd)
    git(repo, "commit", "-q", "-m", "Odd")
    assert "+one = 1\n" in shown(repo, odd)[0]


def test_nothing_that_is_set_up_starts_or_changes_it(repo: Path) -> None:
    commits(repo, app__py=mine("mine"))
    ran = repo.parent / "ran"
    program = repo.parent / "program"
    program.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
    program.chmod(0o700)
    (repo / ".gitattributes").write_text("*.py diff=mine filter=mine\n")
    for name, value in (
        ("diff.external", str(program)),
        ("diff.mine.command", str(program)),
        ("diff.mine.textconv", str(program)),
        ("filter.mine.clean", str(program)),
        ("diff.noprefix", "true"),
        ("diff.mnemonicPrefix", "true"),
        ("color.ui", "always"),
    ):
        git(repo, "config", name, value)
    os.utime(repo / "app.py")
    text, _ = shown(repo, "app.py")
    assert not ran.exists()
    assert (
        text.startswith("diff --git a/app.py b/app.py\n")
        and "\n+row150 = 'mine'\n" in text
    )


def test_a_folder_and_the_same_questions_for_a_thousand_files(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    real = repository.git

    def counts(at: Path, *args: str, **more: Any) -> bytes:
        asked.append(args[0])
        return real(at, *args, **more)

    (repo / "src").mkdir()
    (repo / "src/a.py").write_text("one = 1\n")
    git(repo, "add", "src")
    git(repo, "commit", "-q", "-m", "One")
    monkeypatch.setattr(repository, "git", counts)
    assert "+one = 1\n" in shown(repo, "src")[0]
    one, names = len(asked), [f"src/f{n}.py" for n in range(1000)]
    for name in names:
        (repo / name).write_text("two = 2\n")
    git(repo, "add", "src")
    git(repo, "commit", "-q", "-m", "Many")
    (repo / "other.py").write_text("not asked for\n")
    asked.clear()
    text, about = shown(repo, *names)
    assert len(asked) == one
    assert len(text) <= ROOM and "not asked for" not in text
    assert "`src/f" in about and "more. `git diff " in about
    # Only those that were named, although Git was asked for all.
    assert "src/a.py" not in text + about


def test_two_repositories_share_the_room(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    both = tmp_path / "both"
    for name in ("client", "server"):
        at = both / name
        at.mkdir(parents=True)
        git(at, "init", "-q", "-b", "main")
        commits(at, app__py="one = 1\n")
        (at / "app.py").write_text(f"one = '{name}'\n")
    brief = consult(both, capsys, "client/app.py", "server/app.py")["brief"]
    assert "In `client`:" in brief and "In `server`:" in brief
    assert "+one = 'client'\n" in brief and "+one = 'server'\n" in brief
