"""Every way in which a name can be damaged: what `damaged_names.ways` says of it, and that what it says to do loses
nothing. A name that only Git's own check finds, and one that nobody can name, count as well."""

import os
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from harness_core import (
    damaged_names,
    land,
    landings,
    migration_map,
    own_changes,
    parity,
)
from harness_core.damaged_names import REST
from harness_core.errors import HarnessError
from harness_core.leak import repository

from .test_workspace_members import commit, git

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

SHY, LINE = "refs/heads/shy", "refs/remotes/origin/main"
SECRET = "refs/heads/fix-ghp_" + "0123456789abcdef" * 2 + "0123"


def make(at: Path, form: str = "files") -> Path:
    """A repository with a server, a line, `origin/HEAD`, and `shy` with two commits of its own."""
    server = at / "server"
    git(at, "init", "-q", "-b", "main", str(server))
    for name in ("user.name", "user.email"):
        git(server, "config", name, "a@example.org")
    commit(server, "a.py", "A = 1")
    git(at, "clone", "-q", "--ref-format", form, str(server), "repo")
    repo = at / "repo"
    for name in ("user.name", "user.email"):
        git(repo, "config", name, "a@example.org")
    git(repo, "switch", "-qc", "shy")
    commit(repo, "a.py", "A = 2")
    git(repo, "pack-refs", "--all")
    commit(repo, "a.py", "A = 3")
    git(repo, "switch", "-q", "main")
    git(repo, "branch", "sub/one")
    return repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make(tmp_path)


def names(repo: Path, *, decides: bool = True) -> dict[str, parity.Way]:
    broken: dict[str, parity.Way] = {}
    parity.ref_inventory(repo, broken=broken, decides=decides)
    return broken


def runs(way: parity.Way) -> int:
    """What it says to run, as somebody types it."""
    env = {**os.environ, "GIT_ALLOW_PROTOCOL": "file"}
    done = subprocess.run(
        ["sh", "-c", way.then], env=env, capture_output=True, timeout=20
    )
    return done.returncode


def listed(repo: Path) -> set[str]:
    return set(
        git(repo, "for-each-ref", "--format=%(refname) %(objectname)").splitlines()
    )


def empty(file: Path) -> None:
    file.write_bytes(b"")


def zeros(file: Path) -> None:
    file.write_text("0" * 40 + "\n")


def words(file: Path) -> None:
    file.write_text("garbage\n")


def shut(file: Path) -> None:
    file.chmod(0)


HURTS = pytest.mark.parametrize("hurt", [empty, zeros, words, shut])


@HURTS
@pytest.mark.parametrize("ref", [SHY, LINE, "refs/remotes/origin/HEAD"])
def test_a_damaged_name_comes_back_as_it_was(
    repo: Path, hurt: Callable[[Path], None], ref: str
) -> None:
    # Else a fetch would bring back `origin/HEAD` as well.
    git(repo, "config", "remote.origin.followRemoteHEAD", "never")
    before = listed(repo)
    file = repo / ".git" / ref
    if not file.exists():
        file.write_text(git(repo, "rev-parse", ref) + "\n")
    hurt(file)
    warned: list[str] = []
    said = parity.read(repo, "for-each-ref", "--format=%(refname)", warned=warned)
    (found,) = damaged_names.ways(repo, warned, said.decode().split()).items()
    assert found[0] == ref and found[1].does == "brings it back"
    if hurt is shut:
        assert found[1].then == f"chmod u+r {repo}/.git/{ref}"
        assert "because nobody may read its file" in found[1].said
    else:
        # What was there is kept.
        assert f"|| {{ mv {repo}/.git/{ref} {repo}/.git/damaged-" in found[1].then
    # Git's own check says no more than that.
    assert names(repo) == ({} if ref.endswith("/HEAD") else dict([found]))
    assert runs(found[1]) == 0
    assert listed(repo) == before and not names(repo)


def test_a_line_that_nobody_can_fetch_stays_one_that_nobody_can_read(
    repo: Path,
) -> None:
    """Without the server it would be one that is not here, or stand where it stood long ago."""
    empty(repo / ".git" / LINE)
    way = names(repo)[LINE]
    (repo.parent / "server").rename(repo.parent / "away")
    assert runs(way) == 1
    assert names(repo) == {LINE: way}
    (repo.parent / "away").rename(repo.parent / "server")
    assert runs(way) == 0 and not names(repo)


def on_nothing(repo: Path, ref: str) -> None:
    """In the list of all names it has only zeros. Git hands it out like that, and says nothing of it."""
    git(repo, "pack-refs", "--all")
    packed = repo / ".git/packed-refs"
    tip = git(repo, "rev-parse", ref)
    text = packed.read_text()
    assert f"{tip} {ref}\n" in text
    packed.write_text(text.replace(f"{tip} {ref}\n", f"{'0' * 40} {ref}\n"))


@pytest.mark.parametrize("ref", [SHY, LINE])
def test_a_name_that_stands_on_nothing_is_like_one_that_git_leaves_out(
    repo: Path, ref: str
) -> None:
    git(repo, "symbolic-ref", "refs/heads/alias", ref)
    stood = git(repo, "rev-parse", ref)
    for tip in ("shy~1", stood):
        git(repo, "update-ref", "--create-reflog", ref, tip)
    before = listed(repo)
    on_nothing(repo, ref)
    # An alias of it is all right again as soon as the name itself is.
    (found,) = names(repo).items()
    assert found[0] == ref and found[1].does == "brings it back"
    refs, _ = parity.ref_inventory(repo)
    assert ref not in refs and refs.keys() >= {"refs/heads/main"}
    # As long as it stands there no fetch works, so it goes back to where it stood, and nobody asks the server.
    (repo.parent / "server").rename(repo.parent / "away")
    assert runs(found[1]) == 0
    assert listed(repo) == before and not names(repo)


def test_a_line_that_stands_on_nothing_counts_from_its_log(repo: Path) -> None:
    line = git(repo, "rev-parse", LINE)
    for tip in ("shy", line):
        git(repo, "update-ref", "--create-reflog", LINE, tip)
    on_nothing(repo, LINE)
    assert own_changes.published(repo, [LINE], ()) == ([line], [line])
    (repo / ".git/logs" / LINE).unlink()
    with pytest.raises(HarnessError, match="line_unreadable"):
        own_changes.published(repo, [LINE], ())


@pytest.mark.parametrize(
    ("ref", "look"), [(SHY, "fsck"), (LINE, "ls-remote origin refs/heads/main")]
)
def test_a_name_that_stands_on_nothing_and_of_which_no_log_speaks(
    repo: Path, ref: str, look: str
) -> None:
    on_nothing(repo, ref)
    (repo / ".git/logs" / ref).unlink(missing_ok=True)
    way = names(repo)[ref]
    assert not way.then
    assert "Git's log does not say where it stood" in way.said and look in way.said


@pytest.mark.parametrize("remote", ["team/origin", "team"])
def test_the_name_of_a_remote_can_have_a_slash(repo: Path, remote: str) -> None:
    git(repo, "remote", "add", remote, str(repo.parent / "server"))
    # An older Git has allowed both.
    git(repo, "config", f"remote.{remote.partition('/')[0]}.prune", "false")
    ref = f"refs/remotes/{remote}/main"
    git(repo, "update-ref", ref, LINE)
    empty(repo / ".git" / ref)
    way = names(repo)[ref]
    assert f" fetch {remote} +refs/heads/main:{ref} || " in way.then
    assert runs(way) == 0 and not names(repo)


def test_a_name_of_a_remote_that_is_gone_comes_back_from_the_log(repo: Path) -> None:
    git(repo, "update-ref", "--create-reflog", "refs/remotes/gone/x", "shy")
    stood = git(repo, "rev-parse", "shy")
    empty(repo / ".git/refs/remotes/gone/x")
    way = names(repo)["refs/remotes/gone/x"]
    assert "fetch" not in way.then
    assert runs(way) == 0 and git(repo, "rev-parse", "refs/remotes/gone/x") == stood


@pytest.mark.parametrize("packed", [True, False])
def test_no_way_puts_a_branch_back_to_an_older_commit_without_a_word(
    repo: Path, packed: bool
) -> None:
    """Without its file it is again where it stood when Git packed all names. What came after that has no name then."""
    old = git(repo, "rev-parse", "shy~1")
    if not packed:
        file = repo / ".git/packed-refs"
        rows = file.read_text().splitlines(keepends=True)
        file.write_text("".join(row for row in rows if " refs/heads/shy" not in row))
    empty(repo / ".git" / SHY)
    (repo / ".git/logs" / SHY).unlink()
    way = names(repo)[SHY]
    assert not way.then and "Git's log does not say where it stood" in way.said
    assert (f"it goes back to {old[:12]}, which can be an older" in way.said) is packed
    assert f"`git -C {repo} fsck`" in way.said


def test_whoever_runs_it_after_somebody_else_loses_nothing(repo: Path) -> None:
    """Two people see the same line. The first one goes on working before the second one runs it."""
    for ref in (SHY, LINE, "refs/heads/new"):
        git(repo, "update-ref", "--create-reflog", ref, "shy")
        empty(repo / ".git" / ref)
        way = names(repo)[ref]
        assert runs(way) == 0
        git(repo, "switch", "-q", "--detach", ref)
        newer = commit(repo, "a.py", f"A = '{ref}'")
        git(repo, "update-ref", ref, newer)
        before = listed(repo)
        assert runs(way) == 0
        assert listed(repo) == before and git(repo, "rev-parse", ref) == newer


def test_whoever_runs_it_after_somebody_else_has_given_it_another_commit(
    repo: Path,
) -> None:
    on_nothing(repo, SHY)
    way = names(repo)[SHY]
    git(repo, "update-ref", SHY, "main")
    assert runs(way) != 0
    assert git(repo, "rev-parse", SHY) == git(repo, "rev-parse", "main")


def test_a_step_that_fails_leaves_all_as_it_was(repo: Path) -> None:
    """The log names a commit that is gone, and below the file the name has an older one."""
    log = repo / ".git/logs" / SHY
    last = git(repo, "rev-parse", "shy")
    log.write_text(log.read_text().replace(last, "12" * 20))
    empty(repo / ".git" / SHY)
    found = names(repo)
    assert runs(found[SHY]) != 0
    assert names(repo) == found and (repo / ".git" / SHY).read_bytes() == b""


def test_a_line_that_the_server_has_no_more_does_not_go_back_to_an_older_commit(
    repo: Path,
) -> None:
    server = repo.parent / "server"
    git(server, "branch", "old")
    git(repo, "fetch", "-q", "origin")
    git(repo, "pack-refs", "--all")
    git(server, "switch", "-q", "old")
    commit(server, "a.py", "A = 9")
    git(repo, "fetch", "-q", "origin")
    git(server, "switch", "-q", "main")
    git(server, "branch", "-D", "old")
    ref = "refs/remotes/origin/old"
    empty(repo / ".git" / ref)
    found = names(repo)
    assert runs(found[ref]) != 0 and names(repo) == found


def test_two_names_on_nothing_come_back_one_after_the_other(repo: Path) -> None:
    line = git(repo, "rev-parse", LINE)
    for tip in ("shy", line):
        git(repo, "update-ref", "--create-reflog", LINE, tip)
    before = listed(repo)
    on_nothing(repo, SHY)
    packed = repo / ".git/packed-refs"
    packed.write_text(packed.read_text().replace(f"{line} {LINE}", f"{'0' * 40} {LINE}"))  # fmt: skip
    found = names(repo)
    assert {*found} == {SHY, LINE}
    assert runs(found[LINE]) == 0 and {*names(repo)} == {SHY}
    assert runs(found[SHY]) == 0 and listed(repo) == before


def test_what_is_kept_of_two_names_lies_in_two_files(repo: Path) -> None:
    for name in ("a/b", "a-b", "a%2Fb"):
        git(repo, "branch", name)
        (repo / ".git/refs/heads" / name).write_text(name)
    for way in names(repo).values():
        assert runs(way) == 0
    kept = sorted(one.read_text() for one in (repo / ".git").glob("damaged-*"))
    assert kept == ["a%2Fb", "a-b", "a/b"]


# ---- What a name looks like ---------------------------------------------------------------------------------------------


def test_a_line_break_in_a_name_never_leads_to_the_healthy_branch(repo: Path) -> None:
    tip = git(repo, "rev-parse", "shy")
    stray = repo / ".git/refs/heads/shy\nbar"
    stray.write_text(tip + "\n")
    for decides in (False, True):
        (found,) = names(repo, decides=decides).items()
        assert found[0] == "refs/heads/shy\nbar"
        assert not found[1].then and "shy" not in found[1].said
        assert "not shown here" in found[1].said
    # Also if Git ever says only a part of it.
    said = ["warning: ignoring ref with broken name refs/heads/shy"]
    assert [*damaged_names.ways(repo, said, {SHY})] == [REST]
    said = ["warning: ignoring ref with broken name refs/heads/sh"]
    assert [*damaged_names.ways(repo, said, {SHY})] == [REST]
    said = ["warning: ignoring broken ref refs/heads/shy"]
    assert [*damaged_names.ways(repo, said, {SHY})] == [REST]


@pytest.mark.parametrize("ref", ["refs/heads/main 2", "refs/remotes/origin/main 2"])
def test_what_a_name_has_that_git_does_not_allow_is_kept(repo: Path, ref: str) -> None:
    """Some programs that copy a folder make a second file beside the first one. It can be the only one with a commit."""
    alone = git(repo, "commit-tree", "-p", "shy", "-m", "alone", "shy^{tree}")
    (repo / ".git" / ref).write_text(alone + "\n")
    way = names(repo)[ref]
    kind = "branch called main 2" if "heads" in ref else "name called origin/main 2"
    assert way.said == f"Git allows no {kind}. It has commit {alone[:12]}"
    assert runs(way) == 0 and not names(repo)
    kept = way.does.removeprefix("keeps that as ")
    assert git(repo, "rev-parse", f"refs/heads/{kept}") == alone
    # One without a commit is only put aside.
    empty(repo / ".git" / ref)
    way = names(repo)[ref]
    assert way.does == "puts it aside" and runs(way) == 0 and not names(repo)


@HURTS
def test_no_secret_in_a_name_reaches_a_sentence(
    repo: Path, hurt: Callable[[Path], None]
) -> None:
    git(repo, "branch", SECRET.removeprefix("refs/heads/"))
    hurt(repo / ".git" / SECRET)
    (found,) = names(repo).items()
    assert found[0] == SECRET and damaged_names.shown(SECRET) == ""
    assert "ghp_" not in str(found[1]) + repr(found[1])
    assert f"`git -C {repo} refs verify` says which" in found[1].said


# ---- What Git does not say itself ---------------------------------------------------------------------------------------


def bad_line(repo: Path) -> None:
    file = repo / ".git/packed-refs"
    file.write_text(
        file.read_text().replace(" refs/heads/shy\n", " refs/heads/s..hy\n")
    )


def shut_folder(repo: Path) -> None:
    shut(repo / ".git/refs/heads/sub")


def test_what_git_leaves_out_without_a_word_is_a_doubt_for_whoever_decides(
    repo: Path,
) -> None:
    git(repo, "branch", "sub/two")
    shut_folder(repo)
    assert not names(repo, decides=False)
    found = names(repo)
    assert [*found] == [REST]
    assert str(found[REST]).endswith(f"`git -C {repo} refs verify` can say more")
    (repo / ".git/refs/heads/sub").chmod(0o700)


def test_a_name_in_the_list_of_all_names_that_git_does_not_allow(repo: Path) -> None:
    git(repo, "pack-refs", "--all")
    bad_line(repo)
    for decides in (False, True):
        ((ref, way),) = names(repo, decides=decides).items()
        assert ref == "refs/heads/s..hy" and not way.then


@pytest.mark.parametrize("gone", [False, True], ids=["", "its folder is gone"])
def test_a_checkout_whose_own_head_is_damaged_is_named(repo: Path, gone: bool) -> None:
    folder = repo.parent / "wt"
    git(repo, "worktree", "add", "-q", "--detach", str(folder), "shy")
    alone = commit(folder, "a.py", "A = 4")
    head = repo / ".git/worktrees/wt/HEAD"
    empty(head)
    trees = parity.worktrees(repo)
    assert [*damaged_names.headless(trees)] == [str(folder)]
    if gone:
        folder.rename(repo.parent / "elsewhere")
    ((key, way),) = names(repo).items()
    assert key == str(folder) and not way.then
    assert way.said.endswith(f"{head} is damaged. By its log it stood at {alone}")
    head.write_text(alone + "\n")
    assert not names(repo) and not damaged_names.headless(parity.worktrees(repo))


def test_a_branch_without_a_commit_is_no_damage(repo: Path) -> None:
    git(repo, "worktree", "add", "-q", "--orphan", "-b", "new", str(repo.parent / "wt"))
    assert not names(repo) and not damaged_names.headless(parity.worktrees(repo))


def no_line_break(git_: Path) -> None:
    (git_ / SHY).write_text((git_ / SHY).read_text().strip())


def more_behind_it(git_: Path) -> None:
    (git_ / SHY).write_text((git_ / SHY).read_text() + "more\nand 'more\n")


def lock(git_: Path) -> None:
    empty(git_ / f"{SHY}.lock")


def another_kind(git_: Path) -> None:
    (git_ / "refs/t3").mkdir()
    empty(git_ / "refs/t3/x")


def head_to_nowhere(git_: Path) -> None:
    (git_ / "refs/remotes/origin/HEAD").write_text("ref: refs/remotes/origin/gone\n")


def shut_tags(git_: Path) -> None:
    (git_ / "refs/tags/v").mkdir(parents=True)
    shut(git_ / "refs/tags/v")


@pytest.mark.parametrize(
    "harmless",
    [no_line_break, more_behind_it, lock, another_kind, head_to_nowhere, shut_tags],
)
def test_what_git_reads_or_nobody_asks_for_is_no_doubt(
    repo: Path, harmless: Callable[[Path], None]
) -> None:
    harmless(repo / ".git")
    assert not names(repo)
    with_tags = repo / ".git/refs/tags/v"
    if with_tags.is_dir():
        with_tags.chmod(0o700)


def test_whoever_wants_other_names_hears_of_those(repo: Path) -> None:
    another_kind(repo / ".git")
    empty(repo / ".git" / SHY)
    there = {"refs/heads/main", LINE, "refs/heads/sub/one"}
    found = damaged_names.ways(repo, [], there, decides=True, asked=("refs/t3/",))
    assert [*found] == ["refs/t3/x"]


def list_empty(at: Path) -> None:
    empty(at / "tables.list")


def list_gone(at: Path) -> None:
    (at / "tables.list").unlink()


def list_wrong(at: Path) -> None:
    words(at / "tables.list")


def table_damaged(at: Path) -> None:
    for one in at.glob("*.ref"):
        words(one)


def table_shut(at: Path) -> None:
    for one in at.glob("*.ref"):
        shut(one)


@pytest.mark.parametrize(
    "hurt", [list_empty, list_gone, list_wrong, table_damaged, table_shut]
)
def test_a_damaged_table_of_names_is_a_doubt(
    tmp_path: Path, hurt: Callable[[Path], None]
) -> None:
    """Git answers as if there were no name at all, and says nothing beside it."""
    repo = make(tmp_path, "reftable")
    assert not names(repo)
    hurt(repo / ".git/reftable")
    try:
        found = names(repo)
    except HarnessError as exc:
        assert exc.code == "leak_git_failed"
    else:
        assert [*found] == [REST] and not found[REST].then


# ---- The words of Git -----------------------------------------------------------------------------------------------------


def without_line_end(repo: Path) -> None:
    (repo / ".git/ORIG_HEAD").write_text(git(repo, "rev-parse", "main"))


def another_word(repo: Path) -> None:
    (repo / ".git/ORIG_HEAD").write_text("garbage\n")


def no_packed(repo: Path) -> None:
    empty(repo / ".git/packed-refs")


@pytest.mark.parametrize("strange", [without_line_end, another_word, no_packed])
def test_a_sentence_of_git_that_nobody_knows_is_shown_and_closes_nothing(
    repo: Path, strange: Callable[[Path], None]
) -> None:
    """Of a file beside the names that closed every landing in the repository."""
    git(repo, "update-ref", "refs/heads/shy", "shy", "shy")
    strange(repo)
    assert not names(repo)
    said: list[str] = []
    refs, _ = parity.ref_inventory(repo, broken={}, decides=True, remarks=said)
    assert "refs/heads/shy" in refs
    (one,) = said
    assert one.startswith("Git says something that the harness does not know: ")
    assert "ORIG_HEAD" in one or "packed-refs" in one
    # Only a number that would be given twice waits for somebody to look.
    assert migration_map._names(repo)[1] == said  # pyright: ignore[reportPrivateUsage]


def test_what_a_newer_git_says_in_other_words_leads_to_the_name_all_the_same(
    repo: Path,
) -> None:
    empty(repo / ".git" / SHY)
    warned, said = ["warning: skipping broken ref refs/heads/shy"], list[str]()
    there = {"refs/heads/main", LINE, "refs/heads/sub/one"}
    assert not damaged_names.ways(repo, warned, there, remarks=said)
    assert said == [
        f"Git says something that the harness does not know: {warned[0]}",
    ]
    # Whoever decides asks for more, and gets the name.
    assert [*damaged_names.ways(repo, warned, there, decides=True)] == [SHY]


def test_no_secret_in_a_sentence_that_nobody_knows_is_shown(repo: Path) -> None:
    said: list[str] = []
    for one in (SECRET, "refs/heads/a\x1b[2Jb"):
        warned = [f"warning: skipping broken ref {one}"]
        damaged_names.ways(repo, warned, (), remarks=said)
    assert len(said) == 2 and all("is not shown here" in one for one in said)


def test_what_git_says_whatever_it_is_asked_is_no_doubt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For example of settings that it may not read. That is nothing about a name, and would stop all work."""
    real = repository.git

    def says(
        cwd: Path, *args: str, warned: list[str] | None = None, **named: Any
    ) -> bytes:
        if warned is not None:
            warned.append("warning: unable to access '/x/config': Permission denied")
        return real(cwd, *args, warned=warned, **named)

    monkeypatch.setattr(parity, "git", says)
    assert not names(repo) and not names(repo, decides=False)
    shut_folder(repo)
    assert [*names(repo)] == [REST]
    (repo / ".git/refs/heads/sub").chmod(0o700)


def test_somebody_who_watches_git_makes_no_doubt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_TRACE", "1")
    monkeypatch.setenv("GIT_TRACE_SETUP", "1")
    assert not names(repo) and not names(repo, decides=False)


def verify_says(
    monkeypatch: pytest.MonkeyPatch, line: str, times: int = 9
) -> list[int]:
    """What Git's own check says beside all that is true, for so many times."""
    asked: list[int] = []
    real = parity.read

    def says(
        at: Path, *args: str, warned: list[str] | None = None, **named: Any
    ) -> bytes:
        said = real(at, *args, warned=warned, **named)
        if args[:2] == ("refs", "verify"):
            asked.append(1)
            if warned is not None and len(asked) <= times:
                warned.append(line)
        return said

    monkeypatch.setattr(parity, "read", says)
    return asked


@pytest.mark.parametrize(
    "line",
    [
        "warning: error opening directory '.git/refs/heads': Permission denied",
        "error: cannot read ref file '.git/refs/heads/gone': No such file or directory",
        "error: unable to open '.git/packed-refs': Permission denied",
    ],
)
def test_a_branch_that_moves_meanwhile_is_no_doubt(
    repo: Path, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    with monkeypatch.context() as patch:
        asked = verify_says(patch, line, 1)
        assert not names(repo) and len(asked) == 2
    # What it says again is one.
    verify_says(monkeypatch, line)
    assert [*names(repo)] == [REST]


def test_a_name_that_is_whole_again_at_the_second_look_is_no_doubt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = "error: refs/heads/gone: badRefContent: "
    with monkeypatch.context() as patch:
        verify_says(patch, line, 1)
        assert not names(repo)
    verify_says(monkeypatch, line)
    assert [*names(repo)] == ["refs/heads/gone"]


def test_a_git_that_gives_up_the_second_time_takes_nothing_back(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shut_folder(repo)
    real, asked = parity.read, list[int]()

    def gives_up(at: Path, *args: str, **named: Any) -> bytes:
        if args[:2] == ("refs", "verify"):
            asked.append(1)
            if len(asked) == 2:
                raise HarnessError("leak_git_failed")
        return real(at, *args, **named)

    monkeypatch.setattr(parity, "read", gives_up)
    assert [*names(repo)] == [REST] and len(asked) == 2
    (repo / ".git/refs/heads/sub").chmod(0o700)


def test_a_slow_git_is_no_damaged_one(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = parity.read

    def slow(at: Path, *args: str, **named: Any) -> bytes:
        if args[:2] == ("refs", "verify"):
            raise HarnessError("leak_git_failed", detail={"reason": "timeout"})
        return real(at, *args, **named)

    monkeypatch.setattr(parity, "read", slow)
    with pytest.raises(HarnessError) as no:
        names(repo)
    assert no.value.detail["reason"] == "timeout"


@pytest.mark.parametrize("number", [1, 1_000])
def test_it_is_one_question_more_for_any_number_of_names(
    repo: Path, monkeypatch: pytest.MonkeyPatch, number: int
) -> None:
    tip = git(repo, "rev-parse", "main")
    said = "".join(f"create refs/heads/x{n} {tip}\n" for n in range(number))
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", "--stdin"],
        input=said.encode(),
        check=True,
        timeout=20,
    )
    asked: list[str] = []
    real = repository.git

    def counts(cwd: Path, *args: str, **named: Any) -> bytes:
        asked.append(next(a for a in args if a[0] != "-" and "=" not in a))
        return real(cwd, *args, **named)

    monkeypatch.setattr(parity, "git", counts)
    assert not names(repo, decides=False) and asked == ["for-each-ref"]
    asked.clear()
    assert not names(repo) and asked == ["for-each-ref", "refs"]


# ---- Whoever goes by them -------------------------------------------------------------------------------------------------


def test_another_damaged_branch_of_the_server_is_no_published_line(repo: Path) -> None:
    """Git speaks of every name that it passes. The work on that branch counted as published on all machines."""
    line = git(repo, "rev-parse", LINE)
    git(repo, "update-ref", "--create-reflog", "refs/remotes/origin/feature", "shy")
    empty(repo / ".git/refs/remotes/origin/feature")
    assert own_changes.published(repo, [LINE], ()) == ([line], [line])
    (repo / ".git/logs/refs/remotes/origin/feature").unlink()
    assert own_changes.published(repo, [LINE], ()) == ([line], [line])
    # And one that has the name of a line is one.
    git(repo, "update-ref", "--create-reflog", "refs/remotes/fork/main", "shy")
    empty(repo / ".git/refs/remotes/fork/main")
    tip = git(repo, "rev-parse", "shy")
    assert own_changes.published(repo, [LINE], ()) == (sorted([line, tip]),) * 2


def shut_server(repo: Path) -> None:
    shut(repo / ".git/refs/remotes/origin")


def lose_tables(repo: Path) -> None:
    empty(repo / ".git/reftable/tables.list")


@pytest.mark.parametrize(
    ("form", "hurt"), [("files", shut_server), ("reftable", lose_tables)]
)
def test_what_nobody_can_see_is_not_replaced_by_the_local_branch(
    tmp_path: Path, form: str, hurt: Callable[[Path], None]
) -> None:
    repo = make(tmp_path, form)
    line, new = git(repo, "rev-parse", LINE), git(repo, "rev-parse", "shy")
    if form == "files":
        # So that its file lies in that folder.
        (repo / ".git/packed-refs").unlink()
        git(repo, "update-ref", LINE, line)
    assert own_changes.published(repo, [LINE], ()) == ([line], [line])
    assert land.pushed([repo], new, {}) is False
    hurt(repo)
    with pytest.raises(HarnessError):
        own_changes.published(repo, [LINE], ())
    # It counted as pushed, as in a repository without a server.
    assert land.pushed([repo], new, {}) is None
    if form == "files":
        (repo / ".git/refs/remotes/origin").chmod(0o700)


def test_without_a_server_its_own_main_counts(repo: Path) -> None:
    git(repo, "remote", "remove", "origin")
    tip = git(repo, "rev-parse", "main")
    assert own_changes.published(repo, [LINE], ()) == ([tip], [])


WHOLE: Mapping[str, str] = {
    "refs/heads/main": "1",
    LINE: "2",
    "refs/remotes/origin/qa": "3",
}
DOUBT = {REST: parity.Way("nobody knows")}


@pytest.mark.parametrize(
    ("gone", "follows", "root", "setting", "line"),
    [
        # Nothing that it depends on is missing.
        ([], "", "refs/heads/main", "", "refs/remotes/origin/qa"),
        ([], LINE, "refs/heads/main", "", LINE),
        ([], "", "refs/heads/main", "origin/main", LINE),
        # What is missing would come first.
        (["refs/remotes/origin/qa"], "", "refs/heads/main", "", ""),
        (["refs/remotes/origin/qa"], LINE, "refs/heads/main", "", LINE),
        ([LINE], LINE, "refs/heads/main", "", ""),
        ([LINE], "", "refs/heads/main", "origin/main", ""),
        (["refs/heads/main"], "", "refs/heads/main", "", ""),
        # A detached root has no branch that could be missing.
        ([], "", "", "", "refs/remotes/origin/qa"),
    ],
)
def test_the_line_is_unknown_as_soon_as_it_depends_on_a_name_that_is_missing(
    gone: list[str], follows: str, root: str, setting: str, line: str
) -> None:
    refs = {ref: tip for ref, tip in WHOLE.items() if ref not in gone}
    ups = {ref: follows if ref == root else "" for ref in refs}
    found, how = parity.resolve_line(refs, ups, root, setting, DOUBT)
    assert found == line and (how == "unreadable") is (not line)
    # Without a doubt it is as it always was.
    assert "unreadable" not in parity.resolve_line(refs, ups, root, setting, ())


def test_a_landing_of_which_nobody_knows_whether_it_arrived_is_not_forgotten(
    repo: Path,
) -> None:
    tip = git(repo, "rev-parse", "main")
    row = landings.Landing(
        "x", tip, tip, ["x"], line=LINE, applied=False, root_branch="sub/one"
    )
    assert landings.went(repo, [row]) == [row]
    shut_folder(repo)
    with pytest.raises(parity.Damaged):
        landings.went(repo, [row])
    (repo / ".git/refs/heads/sub").chmod(0o700)
    git(repo, "branch", "-D", "sub/one")
    assert landings.went(repo, [row]) == []


@pytest.mark.parametrize("name", ["it's", "refs/heads/shy", "worktrees/w/HEAD"])
def test_a_name_is_told_apart_from_a_healthy_one_that_it_quotes(
    repo: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Git writes the path of the file between two signs that a name can have in it too."""
    git(repo, "branch", "it", "main")
    path = f".git/refs/heads/{name}"
    said = f"error: cannot read ref file '{path}': Permission denied"
    with monkeypatch.context() as patch:
        verify_says(patch, said)
        assert [*names(repo)] == [REST]
    # Once it is one of those that Git reads, nothing is wrong with it.
    git(repo, "branch", name, "main")
    for at in (path, repo / path):
        with monkeypatch.context() as patch:
            verify_says(patch, said.replace(path, str(at)))
            assert not names(repo)


def test_a_folder_that_is_called_like_a_part_of_a_name_hides_nothing(
    tmp_path: Path,
) -> None:
    (top := tmp_path / "refs/top").mkdir(parents=True)
    repo = make(top)
    git(repo, "worktree", "add", "-q", "--detach", str(top / "w"))
    head = repo / ".git/worktrees/w/HEAD"
    head.chmod(0)
    (found,) = names(repo).items()
    assert found[0] == str(top / "w")
    assert found[1].then == f"chmod u+r {head}"
    assert runs(found[1]) == 0 and not names(repo)


def test_what_git_advises_is_about_no_name(repo: Path) -> None:
    said = ["hint: Support for grafts is deprecated", "hint:", "hint: Turn this off"]
    assert not damaged_names.ways(repo, said, ())
    other: list[str] = []
    damaged_names.ways(repo, [*said, "warning: something else"], (), remarks=other)
    assert [one.rpartition(": warning: ")[2] for one in other] == ["something else"]


def without_line_break(file: Path) -> None:
    file.write_text(file.read_text().rstrip("\n"))


def with_more_behind(file: Path) -> None:
    file.write_text(file.read_text().rstrip("\n") + " \n\n")


def as_a_link(file: Path) -> None:
    file.unlink(missing_ok=True)
    file.symlink_to("main")


def leads_nowhere(file: Path) -> None:
    file.unlink(missing_ok=True)
    file.symlink_to("never")


@pytest.mark.parametrize(
    ("name", "how"),
    [
        *((n, h) for n in (SHY, "HEAD") for h in (without_line_break, with_more_behind)),
        *(("worktrees/w/HEAD", h) for h in (without_line_break, with_more_behind)),
        *(("refs/heads/also", h) for h in (as_a_link, leads_nowhere)),
    ],
)  # fmt: skip
def test_what_git_reads_all_the_same_is_not_damaged(
    repo: Path, name: str, how: Callable[[Path], None]
) -> None:
    """`git refs verify` has something to say of it. For a `HEAD` that closed every decision in the repository."""
    git(repo, "worktree", "add", "-q", "--detach", str(repo.parent / "w"), "shy")
    before = listed(repo)
    how(repo / ".git" / name)
    said: list[str] = []
    parity.read(repo, "refs", "verify", warned=said)
    assert name in said[0]
    assert not names(repo)
    assert {row for row in listed(repo) if "/also " not in row} == before
