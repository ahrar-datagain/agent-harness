"""What a reader gets to see of a change, with invented repositories. A reader takes what they are shown for all there is."""

import itertools
import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import change_shown, changed_findings, leak, own_changes, radar
from harness_core.errors import HarnessError
from harness_core.leak import repository, review

pytestmark = pytest.mark.usefixtures("isolated_agent_environment", "review_catalog")

LONG = "".join(f"row{n} = {n}\n" for n in range(200))
TOKEN = "ghp_" + "0123456789abcdef" * 2 + "0123"
ROOM = 24_000
SECONDS = itertools.count(1_700_000_000)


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
    # Two of the same second and name would be taken for one that was made anew.
    when = f"--date=@{next(SECONDS)} +0000"
    git(at, "commit", "-q", when, "-m", f"Change {', '.join(names)}")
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
        f"What is shown: everything since `{base[:12]}`, the newest published commit in it, committed or not."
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
    base = commits(repo, app__py=LONG.replace("row", "line"))
    text, about = shown(repo, "app.py", room=600)
    assert text.startswith("diff --git a/app.py b/app.py\n") and len(text) <= 600
    assert "- Of `app.py` this is only the beginning, because the rest has no room. `git diff " in about  # fmt: skip
    # Of one file it says one thing.
    assert about.count("`app.py`") == 1 and "Not in here" not in about
    assert shown(repo, "app.py", room=0)[0] == ""
    (repo / "fresh.py").write_text(LONG)
    text, about = shown(repo, "fresh.py", room=600, since=base)
    assert "Of `fresh.py` this is only the beginning" in about and "Read all of it there" in about  # fmt: skip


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
    assert "+one = 2\n" in text and "began with the very first commit" in about


def test_a_branch_whose_beginning_nobody_can_say_still_shows_what_is_open(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(*_: Any) -> Any:
        raise HarnessError("line_unreadable")

    commits(repo, app__py=mine("committed"))
    (repo / "other.py").write_text("one = 'open'\n")
    monkeypatch.setattr(own_changes, "since", fails)
    text, about = shown(repo, "app.py", "other.py")
    assert text.count("diff --git") == 1 and "+one = 'open'\n" in text
    assert "can't say where the branch began (line_unreadable)" in about


def test_odd_names_and_odd_contents(repo: Path) -> None:
    odd = "a `b`\n```\nc.py"
    (repo / odd).write_text("one = 1\n")
    (repo / "bytes.py").write_bytes(b"one = '\xff'")
    (repo / "zero.py").write_bytes(b"\0")
    (repo / ".env").write_text("NAME=value\n")
    (repo / "rows.csv").write_text("1,2\n")
    (repo / ".gitignore").write_text("kept.py\n")
    (repo / "kept.py").write_text("kept = 1\n")
    (repo / "way.py").symlink_to("/etc/hostname")
    text, about = shown(repo, ".")
    for row in (text + about).split("\n"):
        assert not row.startswith("```")
    assert "+one = '\ufffd'\n\\ No newline at end of file\n" in text
    assert "`zero.py`, it is no text." in about
    assert "`.env`, its name says that it holds secrets." in about
    assert "`rows.csv`, csv, a kind that goes in only from a commit." in about
    assert "NAME=value" not in text and "1,2" not in text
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


# ---- What may go out ----------------------------------------------------------------------------------------------------


def lies(text: str, row: int = 5) -> str:
    """The long file with a secret in one row."""
    return text.replace(f"row{row} = {row}\n", f'row{row} = "{TOKEN}"\n')


@pytest.mark.parametrize(
    "where",
    ["too long", "tail", "unchanged row", "no difference", "only its name", "new"],
)
@pytest.mark.parametrize("command", ["consult", "land-check"])
def test_a_reader_is_sent_to_no_file_that_holds_a_secret_now(
    repo: Path, capsys: pytest.CaptureFixture[str], where: str, command: str
) -> None:
    """Whether the brief shows the place or not: the reader reads more than that."""
    many = "".join(f"line{n} = {n}\n" for n in range(3000))
    names = ["app.py", "other.py"]
    if where == "too long":
        commits(repo, app__py=mine("mine"), other__py=f'one = "{TOKEN}"\n{many}')
    elif where == "tail":
        commits(repo, other__py=f'{many}one = "{TOKEN}"\n')
    elif where in ("unchanged row", "no difference"):
        # Somebody else has published it long ago.
        commits(repo.parent / "server", app__py=lies(LONG))
        git(repo, "pull", "-q", "--rebase", "origin", "main")
        if where == "unchanged row":
            commits(repo, app__py=lies(LONG).replace("row150 = 150", "row150 = 'mine'"))
        else:
            commits(repo, other__py="one = 2\n")
    elif where == "only its name":
        (repo / ".env").write_text("PLACE=here\n")
        git(repo, "add", "-f", ".env")
        git(repo, "commit", "-qm", "Settings")
        names = [".env"]
    else:
        (repo / "fresh.py").write_text(f'one = "{TOKEN}"\n')
        names = ["fresh.py"]
    capsys.readouterr()
    if command == "consult":
        packet = consult(repo, capsys, *names)
        said = json.dumps(packet)
        assert not packet["ok"] and packet["leak_hits"]
        assert "git diff" not in packet["brief"]
    else:
        code = harness_cli.main(["land-check", "--workspace", str(repo), "--review-packet", *names])  # fmt: skip
        said = capsys.readouterr().out
        assert code == 3 and "Refusing to emit review packet" in said
        assert names[-1] in said or "app.py" in said, "it names the file"
    assert TOKEN not in said and "+PLACE" not in said


def test_what_somebody_has_accepted_stops_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    commits(repo.parent / "server", app__py=lies(LONG))
    git(repo, "pull", "-q", "--rebase", "origin", "main")
    commits(repo, app__py=lies(LONG).replace("row150 = 150", "row150 = 'mine'"))

    def accepted(*_: object) -> list[Any]:
        return []

    monkeypatch.setattr(review.Review, "filter", accepted)
    packet = consult(repo, capsys, "app.py")
    assert packet["ok"] and "'mine'" in packet["brief"] and TOKEN not in packet["brief"]


def test_a_look_for_secrets_that_failed_is_not_a_clean_one(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A file that Python can't read is what somebody may just want an opinion on.
    commits(repo, app__py="def broken(:\n")
    packet = consult(repo, capsys, "app.py")
    assert packet["ok"] and "+def broken(:" in packet["brief"]

    def fails(*_: object, **__: object) -> None:
        raise ValueError("incomplete leak scan")

    monkeypatch.setattr(changed_findings, "_leaks", fails)
    packet = consult(repo, capsys, "app.py")
    assert not packet["ok"]
    assert [hit["pattern"] for hit in packet["leak_hits"]] == ["scan.not_done"]


def test_a_removed_secret_is_not_shown_by_a_command_either(repo: Path) -> None:
    server = repo.parent / "server"
    many = "".join(f"line{n} = {n}\n" for n in range(3000))
    commits(server, other__py=f'one = "{TOKEN}"\n')
    (server / ".env").write_text("PLACE=here\n")
    git(server, "add", "-f", ".env")
    git(server, "commit", "-qm", "Settings")
    git(repo, "pull", "-q", "--rebase", "origin", "main")
    git(repo, "rm", "-q", ".env")
    commits(repo, other__py=many, app__py=mine("mine"))
    names = "app.py", "other.py", ".env"
    text, about = shown(repo, *names, rules=leak.Ruleset.local())
    assert "'mine'" in text and "PLACE" not in text and TOKEN not in text
    assert "in a line that was removed may not leave this machine" in about
    assert "git diff" not in about and "no room" not in about


def test_new_files_of_every_kind_are_shown(repo: Path) -> None:
    (repo / "package.json").write_text('{"name": "project"}\n')
    (repo / "index.html").write_text("<p>Hello</p>\n")
    text, _ = shown(repo, "package.json", "index.html")
    assert '+{"name": "project"}\n' in text and "+<p>Hello</p>\n" in text


# ---- Where the change of a branch begins --------------------------------------------------------------------------------


def rebased(repo: Path, step: str, onto: str) -> None:
    """`rebase -i`, with this step for the second commit."""
    todo, words = f"sed -i '2s/^pick/{step}/'", "sed -i '1s/$/ again/'"
    git(repo, "-c", f"sequence.editor={todo}", "-c", f"core.editor={words}", "rebase", "-q", "-i", onto)  # fmt: skip


def later_on_the_server(repo: Path) -> None:
    commits(repo.parent / "server", other__py="theirs = 1\n")
    git(repo, "fetch", "-q")


def merges_what_is_new(repo: Path) -> None:
    later_on_the_server(repo)
    git(repo, "merge", "-q", "--no-edit", "origin/main")


def merges_and_goes_on(repo: Path) -> None:
    merges_what_is_new(repo)
    commits(repo, words__md="mine-3\n")


def pulls_what_is_new(repo: Path) -> None:
    later_on_the_server(repo)
    git(repo, "pull", "-q", "--rebase", "origin", "main")


def undoes_a_reset(repo: Path) -> None:
    git(repo, "reset", "-q", "--hard", "HEAD~2")
    git(repo, "reset", "-q", "--hard", "HEAD@{1}")


def makes_one_of_all(repo: Path) -> None:
    git(repo, "reset", "-q", "--soft", "HEAD~2")
    git(repo, "commit", "-qm", "One")


def goes_on_under_another_name(repo: Path) -> None:
    git(repo, "branch", "-m", "other-name")
    commits(repo, words__md="mine-3\n")


def loses_its_log(repo: Path) -> None:
    (repo / ".git/logs/refs/heads/orders").unlink()


def loses_the_beginning_of_its_log(repo: Path) -> None:
    log = repo / ".git/logs/refs/heads/orders"
    log.write_text("".join(log.read_text().splitlines(keepends=True)[1:]))


def goes_on_without_a_branch(repo: Path) -> None:
    git(repo, "switch", "-q", "--detach")
    commits(repo, words__md="mine-3\n")


def does(*args: str) -> Callable[[Path], None]:
    def day(repo: Path) -> None:
        if args:
            git(repo, *args)

    return day


def tidies(step: str, onto: str) -> Callable[[Path], None]:
    def day(repo: Path) -> None:
        rebased(repo, step, onto)

    return day


DAYS: dict[str, Callable[[Path], None]] = {
    "nothing": does(),
    "amend": does("commit", "-q", "--amend", "-m", "Again"),
    "squash": tidies("squash", "HEAD~2"),
    "reword": tidies("reword", "HEAD~2"),
    "other dates": does("rebase", "-q", "--reset-author-date", "HEAD~2"),
    "again": does("switch", "-q", "-C", "orders"),
    "reset and back": undoes_a_reset,
    "one of all": makes_one_of_all,
    "another name": goes_on_under_another_name,
    "in the middle of a rebase": tidies("edit", "HEAD~2"),
    "rebase from the published one": tidies("squash", "origin/main"),
    "merge": merges_what_is_new,
    "merge and go on": merges_and_goes_on,
    "pull with a rebase": pulls_what_is_new,
    "without a branch": goes_on_without_a_branch,
    "no log": loses_its_log,
    "no beginning of the log": loses_the_beginning_of_its_log,
}
ALL_THAT_IS_OPEN = {*list(DAYS)[-8:]}
"""After these nobody can tell the commit below from the own ones. Then it is shown as well, and that is said."""


@pytest.mark.parametrize("day", DAYS)
@pytest.mark.parametrize("on", ["published", "not published"])
def test_all_that_a_branch_has_made_is_shown_whatever_was_done_with_it(
    repo: Path, day: str, on: str
) -> None:
    """And nothing that others have published."""
    if on == "not published":
        git(repo, "switch", "-q", "main")
        commits(repo, below__py="below = 1\n")
        git(repo, "switch", "-q", "-C", "orders", "main")
    commits(repo, app__py=mine("mine-0"))
    commits(repo, app__py=mine("mine-1"))
    commits(repo, own__py="mine-2\n")
    DAYS[day](repo)
    # A rebase that waits in the middle has not come to the last one yet.
    there = git(repo, "archive", "--format=tar", "HEAD")
    made = {word for word in ("mine-1", "mine-2", "mine-3") if word in there}
    assert "mine-1" in made
    text, about = shown(repo, ".")
    assert {word for word in ("mine-1", "mine-2", "mine-3") if word in text} == made, about  # fmt: skip
    assert "theirs" not in text
    assert "nothing was committed" not in about and "No difference" not in about
    everything = on == "published" or day in ALL_THAT_IS_OPEN
    assert ("the newest published commit in it" in about) == everything, about
    if on == "not published":
        assert ("below = 1" in text) == everything
        below = "Below that lies 1 commit that is not published either"
        assert (below in about) != everything


@pytest.mark.parametrize("how", ["follows", "is moved"])
@pytest.mark.parametrize("day", ["squash", "reword", "one of all", "reset and back"])
def test_a_branch_that_went_elsewhere_before_its_first_commit(repo: Path, how: str, day: str) -> None:  # fmt: skip
    """Where it was made lies below it then, or isn't in it at all. What somebody tidies up is no beginning all the same."""
    if how == "follows":
        later_on_the_server(repo)
        git(repo, "merge", "-q", "--ff-only", "origin/main")
    else:
        # Made on one commit that isn't published, and put on another one by a program that says nothing of it.
        commits(repo, below__py="below = 1\n")
        git(repo, "switch", "-q", "-c", "there")
        other = git(repo, "commit-tree", "-p", "main", "-m", "Other", "main^{tree}")
        git(repo, "update-ref", "refs/heads/there", other)
        git(repo, "reset", "-q", "--hard")
    commits(repo, app__py=mine("mine-0"))
    commits(repo, app__py=mine("mine-1"))
    commits(repo, own__py="mine-2\n")
    DAYS[day](repo)
    text, about = shown(repo, ".")
    assert "mine-1" in text and "mine-2" in text and "theirs" not in text
    assert "the newest published commit in it" in about


def test_a_branch_begins_where_it_was_made(repo: Path) -> None:
    """The published line can be far below: nobody publishes from here, or the branch stands on another one."""
    git(repo, "switch", "-q", "main")
    commits(repo, other__py="below = 1\n")
    top = commits(repo, words__md="Below\n")
    git(repo, "switch", "-q", "-c", "first")
    names = "app.py", "other.py", "words.md"
    (repo / "app.py").write_text(mine("open"))
    # Before the first commit only what is open is its own.
    text, about = shown(repo, *names)
    assert "'open'" in text and "below" not in text and "Below" not in text
    assert "nothing was committed on `first` since it was made" in about
    assert "Below that lie 2 commits that are not published either" in about
    tip = commits(repo, app__py=mine("first"))
    text, about = shown(repo, *names)
    assert "'first'" in text and "below" not in text
    assert f"everything since `{top[:12]}`, where `first` began" in about
    # A branch on a branch, by the same writer in the same folder.
    git(repo, "switch", "-q", "-c", "second")
    (repo / "words.md").write_text("Second\n")
    text, about = shown(repo, *names)
    assert "+Second" in text and "'first'" not in text
    assert "Below that lie 3 commits" in about
    commits(repo, words__md="Second\n")
    text, about = shown(repo, *names)
    assert "+Second" in text and "'first'" not in text and f"since `{tip[:12]}`" in about  # fmt: skip
    text, _ = shown(repo, *names, since="main")
    assert "+Second" in text and "'first'" in text
    # The one below was made anew, and the one above follows it.
    git(repo, "switch", "-q", "first")
    commits(repo, app__py=mine("again"))
    new = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "second")
    git(repo, "rebase", "-q", "first")
    text, about = shown(repo, *names)
    assert "+Second" in text and "'again'" not in text and f"since `{new[:12]}`" in about  # fmt: skip
    # A branch that only brings others together has no commit of its own, and that is its change.
    git(repo, "switch", "-q", "-c", "both", "main")
    git(repo, "merge", "-q", "--no-ff", "--no-edit", "second")
    text, about = shown(repo, *names)
    assert "+Second" in text and "'again'" in text and f"since `{top[:12]}`" in about


@pytest.mark.parametrize("line", ["qa", "next"])
def test_a_project_whose_work_comes_together_on_another_line(repo: Path, line: str) -> None:  # fmt: skip
    """There `main` lies far below, for example what the clients have. What is on `qa` is published all the same."""
    server = repo.parent / "server"
    git(server, "switch", "-q", "-c", line)
    commits(server, words__md="theirs-0\n")
    git(repo, "fetch", "-q")
    if line == "next":
        (repo / ".harness.toml").write_text('[migrations]\nqa = "origin/next"\n')
    git(repo, "switch", "-q", "-c", "piece", f"origin/{line}")
    commits(repo, app__py=mine("mine-1"))
    _, about = shown(repo, ".")
    assert "newest published commit in it" in about and "Below that" not in about
    commits(server, other__py="theirs = 1\n")
    git(repo, "fetch", "-q")
    git(repo, "merge", "-q", "--no-edit", f"origin/{line}")
    text, about = shown(repo, "app.py", "other.py", "words.md")
    assert "mine-1" in text and "theirs" not in text
    # What has to be read before it goes out begins there as well.
    base, open_ = own_changes.began(repo, "piece", git(repo, "rev-parse", "HEAD"))
    assert base == git(repo, "rev-parse", f"origin/{line}") and len(open_) == 2


def test_a_branch_from_elsewhere(repo: Path) -> None:
    server = repo.parent / "server"
    # Somebody else's branch: nothing on it is of this folder, and it says how to see what is on it.
    git(server, "switch", "-q", "-c", "far")
    commits(server, words__md="Far\n")
    git(repo, "fetch", "-q")
    git(repo, "switch", "-q", "-c", "looks", "origin/far")
    text, about = shown(repo, "words.md")
    assert text == "" and "Below that lies 1 commit that is not published either: `harness consult --from COMMIT`" in about  # fmt: skip
    assert "+Far" in shown(repo, "words.md", since="origin/main")[0]
    # One that came here with its commits, as with a thread that moves, has nobody who began it here.
    git(repo, "fetch", "-q", "origin", "far:came")
    git(repo, "switch", "-q", "came")
    text, about = shown(repo, "words.md")
    assert "+Far" in text and "the newest published commit in it" in about
    # All of it is published by now.
    git(repo, "switch", "-q", "orders")
    (repo / "words.md").write_text("Open\n")
    text, about = shown(repo, "words.md")
    assert "+Open" in text and "all commits of `orders` are published" in about


def test_a_repository_whose_lines_nobody_has_named(tmp_path: Path) -> None:
    server, at = tmp_path / "server", tmp_path / "project"
    server.mkdir()
    git(server, "init", "-q", "-b", "trunk")
    commits(server, app__py=LONG, other__py="one = 1\n")
    git(tmp_path, "clone", "-q", str(server), str(at))
    (at / "app.py").write_text(mine("open"))
    text, about = shown(at, "app.py")
    assert text.count("@@ -") == 1 and "the log of `trunk` doesn't say where it began" in about  # fmt: skip
    git(at, "switch", "-q", "-c", "orders")
    text, about = shown(at, "app.py")
    assert "row0 = 0" not in text and "+row150 = 'open'" in text
    assert "not published either" not in about, "nobody can count that here"
    commits(at, app__py=mine("mine"))
    text, _ = shown(at, "app.py")
    assert text.count("@@ -") == 1 and "+row150 = 'mine'" in text


# ---- The commands -------------------------------------------------------------------------------------------------------


def test_from_which_commit_is_never_passed_over(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = consult(repo, capsys, "--from", "nobody")
    assert not refused["ok"] and "so name them" in refused["hint"]
    code = harness_cli.main(["consult", "--workspace", str(repo), "--from", "HEAD", "--record-verdict", "pass", "app.py"])  # fmt: skip
    assert code == 2 and "`--from` is for a new brief" in capsys.readouterr().out


def test_what_is_critical_has_the_room_in_whichever_repository_it_is(
    tmp_path: Path,
) -> None:
    both = tmp_path / "both"
    for name in ("a", "b"):
        at = both / name
        at.mkdir(parents=True)
        git(at, "init", "-q", "-b", "main")
        commits(at, app__py="one = 1\n")
        (at / "app.py").write_text(LONG)
    report = {**REPORT, "targets": ["a/app.py", "b/app.py"], "high_risk_paths": ["b/app.py"]}  # fmt: skip
    text = radar.build_review_packet(both, report, max_diff_chars=len(LONG) + 700)
    assert text.index("In `b`:") < text.index("In `a`:")
    assert text.count("+row199 = 199\n") == 1, (
        "one is whole, the other has what is left"
    )
    way = re.search(r"Of `app\.py` this is only the beginning, .+ `(git -C a diff .+)` shows all of it\.", text)  # fmt: skip
    assert way
    out = subprocess.run(shlex.split(way[1]), cwd=both, capture_output=True, text=True)
    assert "+row150 = 150\n" in out.stdout


REPORT: dict[str, Any] = {"ok": True, "collisions": [], "leak_hits": []}
