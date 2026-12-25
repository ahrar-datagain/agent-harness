"""The landing decision must scan Git objects using the same baseline as the range CLI."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from tests.check_who_has import ACTOR, LINE, Day

import harness_cli
from harness_cli import release_check
from harness_core import land, leak, paths, radar
from harness_core.leak import repository
from harness_core.leak.model import Match
from harness_core.leak.registration import State
from harness_core.leak.repository import Repository
from harness_core.leak.review import WorkspaceScan, push_selection

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


def git(repo: Path, *args: str, data: str | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=data,
        capture_output=True,
        check=True,
        text=True,
        timeout=8,
    ).stdout.strip()


@pytest.mark.parametrize(
    "kind", ["clean", "address", "term", "secret", "removed_later"]
)
def test_range_matches_land(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    cfg = paths.resolve()
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "dev@example.org")
    for marker in [
        "packages/harness-cli/pyproject.toml",
        "packages/harness-core/pyproject.toml",
        "skills/manifest.json",
    ]:
        file = repo / marker
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("")
        git(repo, "add", "--", marker)
    git(repo, "commit", "-qm", "initial")
    git(repo, "switch", "-qc", "feature")
    term = "Synthetic" + "RestrictedTerm"
    cfg.leak_denylist.parent.mkdir(parents=True)
    cfg.leak_denylist.write_text(term + "\n")
    cfg.leak_denylist.chmod(0o600)
    values = {
        "clean": "safe",
        "address": "sample" + "@" + "dummy-corp.dev",
        "term": term,
        "secret": "AK" + "IA" + "98765432" + "10ABCDEF",
        "removed_later": term,
    }
    test = repo / "test_case.py"
    test.write_text(
        """import pytest
@pytest.fixture
def case():
    return """
        + repr(values[kind])
        + "\n"
    )
    git(repo, "add", "--", test.name)
    git(repo, "commit", "-qm", "add test")
    if kind == "removed_later":
        git(repo, "rm", "-q", "--", test.name)
        git(repo, "commit", "-qm", "remove test")
    git(repo, "switch", "-q", "main")
    monkeypatch.chdir(repo)
    expected = 0 if kind == "clean" else 3
    assert harness_cli.main(["leak", "scan", "--range", "main..feature"]) == expected
    assert harness_cli.main(["land", "feature", "--workspace", str(repo)]) == expected
    result = land.land_branch(
        cfg,
        repo,
        radar.current_actor(),
        "feature",
        apply=True,
        ruleset=leak.Ruleset.local(leak.Denylist.load(cfg.leak_denylist)),
    )
    assert result["ok"] == (expected == 0), result
    if expected:
        assert any(
            hit["path"] == test.name and hit["line"] == 4 for hit in result["leak_hits"]
        ), result
        assert values[kind] not in str(result["leak_hits"])
    else:
        assert result["applied"] and test.exists()


def test_range_review_uses_one_snapshot_and_batched_git(tmp_path: Path) -> None:
    import sqlite3
    import tomllib
    from unittest.mock import patch

    from harness_core.leak.repository import Repository
    from harness_core.leak.review import WorkspaceScan

    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "dev@example.org")
    git(repo, "commit", "-qm", "base", "--allow-empty")
    cfg = paths.resolve()
    cfg.leak_denylist.parent.mkdir(parents=True)
    cfg.leak_denylist.write_text("Exampleliteral\n")
    (repo / ".harness.toml").write_text('[leak]\nprivate_names="allow"\n')
    source = Repository.at(repo)
    blob = git(repo, "hash-object", "-w", "--stdin", data="Exampleliteral\n")
    calls: list[int] = []
    for count in (1, 1000):
        tree = git(
            repo,
            "mktree",
            data="".join(f"100644 blob {blob}\tfile-{i}.txt\n" for i in range(count)),
        )
        tip = git(repo, "commit-tree", tree, "-p", "main", "-m", "change")
        scan = WorkspaceScan(cfg)
        with (
            patch.object(tomllib, "load", wraps=tomllib.load) as policy,
            patch.object(leak.Denylist, "load", wraps=leak.Denylist.load) as private,
            patch.object(sqlite3, "connect", side_effect=AssertionError) as sql,
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as external,
        ):
            assert not scan.range_hits(source, f"main..{tip}")
            assert scan.allowed_matches == count
            assert policy.call_count == private.call_count == 1
            assert sql.call_count == 0
            calls.append(external.call_count)
    print("Git calls at 1 and 1,000 paths", calls)
    assert 0 < calls[0] == calls[1]


def test_landing_reuses_deployment_preflight_for_range_and_gate(tmp_path: Path) -> None:
    from unittest.mock import patch

    from harness_core import ui_proof

    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "dev@example.org")
    (repo / ".harness.toml").write_text(
        '[land.environments.stage]\nbase_url="https://stage.example.org"\n'
        'require_deployed_on=["origin/main"]\n'
    )
    git(repo, "add", "--", ".harness.toml")
    git(repo, "commit", "-qm", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-qc", "candidate")
    (repo / "note.txt").write_text("ordinary")
    git(repo, "add", "--", "note.txt")
    git(repo, "commit", "-qm", "candidate")
    git(repo, "switch", "-q", "main")
    with patch.object(
        ui_proof, "validate_deployment_lines", wraps=ui_proof.validate_deployment_lines
    ) as check:
        result = land.land_branch(
            paths.resolve(), repo, radar.current_actor(), "candidate"
        )
        assert result["ok"], result
        assert check.call_count == 1
        assert harness_cli.main(["land", "candidate", "--workspace", str(repo)]) == 0
        assert check.call_count == 2


def _divergent_checkouts(
    tmp_path: Path, *, unrelated: bool = False
) -> tuple[Path, Path]:
    root, task = tmp_path / "root", tmp_path / "task"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "test@example.org")
    (root / ".git/info/exclude").write_text(".venv\n")
    git(root, "commit", "-qm", "root", "--allow-empty")
    if unrelated:
        git(root, "worktree", "add", "-q", "--orphan", "-b", "feature", str(task))
    else:
        git(root, "worktree", "add", "-qb", "feature", str(task))
        (root / "left").touch()
        git(root, "add", "--", "left")
        git(root, "commit", "-qm", "left")
        (task / "right").touch()
        git(task, "add", "--", "right")
        git(task, "commit", "-qm", "right")
        right = git(task, "rev-parse", "HEAD")
        git(task, "merge", "--no-edit", "-q", "main")
        git(root, "merge", "--no-edit", "-q", right)
        assert (
            len(git(root, "merge-base", "--all", "main", "feature").splitlines()) == 2
        )
    (task / "sample.py").write_text("value = 1\n")
    (task / "test_sample.py").write_text(
        "import sample\n\n\ndef test_contract():\n    assert sample.value == 1\n"
    )
    (task / "pytest.ini").touch()
    (task / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    git(task, "add", "--", "sample.py", "test_sample.py", "pytest.ini")
    git(task, "commit", "-qm", "feature")
    return root, task


@pytest.mark.parametrize("unrelated", [False, True])
def test_linked_check_and_submit_use_a_valid_baseline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    unrelated: bool,
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "writer")
    root, task = _divergent_checkouts(tmp_path, unrelated=unrelated)
    monkeypatch.chdir(task)
    here = ["--workspace", str(task), "--json"]
    check = ["verify", "sample.py", *here]
    assert harness_cli.main(check) == 0
    assert json.loads(capsys.readouterr().out)["receipt"]["run_tests"]
    assert (
        harness_cli.main(
            ["work", "start", "Example", "--offline", "--files", "sample.py", *here]
        )
        == 0
    )
    capsys.readouterr()
    assert harness_cli.main(["work", "submit", "--strict", "--no-comment", *here]) == 0
    assert json.loads(capsys.readouterr().out)["land_check"]["ok"]
    if unrelated:
        assert (
            harness_cli.main(
                ["land", "feature", "--workspace", str(root), "--into", "main"]
            )
            == 3
        )
        assert "have no common commit" in capsys.readouterr().out
    (task / "sample.py").write_text("value=1\n")
    assert harness_cli.main(check) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["format_findings"] and not report["comparison_errors"]


def test_crossed_merges_preview_the_actual_incoming_range_and_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import patch

    from harness_cli import leak as leak_cli

    root, task = _divergent_checkouts(tmp_path)
    monkeypatch.chdir(root)
    target = git(root, "rev-parse", "main")
    source = git(root, "rev-parse", "feature")
    span = f"{target}..{source}"
    incoming = git(root, "rev-list", "--reverse", span).splitlines()
    args = ["land", "feature", "--workspace", str(root), "--into", "main", "--json"]
    for mode in ([], ["--apply", "--keep"]):
        with patch.object(leak_cli, "range_hits", wraps=leak_cli.range_hits) as scan:
            assert harness_cli.main([*args, *mode]) == 3
            report = json.loads(capsys.readouterr().out)
            assert report["verdict"] == "BLOCKED" and not report["applied"]
            assert "merge" in " ".join(report["reasons"]).lower()
            assert report["ahead"] == len(incoming) == 2
            assert report["commits"] == [commit[:12] for commit in incoming]
            assert scan.call_count == 1 and scan.call_args.args[-1] == span
        assert git(root, "rev-parse", "HEAD") == target
        assert git(task, "rev-parse", "HEAD") == source
    git(task, "merge", "-q", "--no-edit", target)
    assert harness_cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "READY"
    assert harness_cli.main([*args, "--apply", "--keep"]) == 0
    assert json.loads(capsys.readouterr().out)["applied"]
    assert git(root, "rev-parse", "HEAD") == git(task, "rev-parse", "HEAD")


KEY = "gh" + "p_" + "abcXYZ121" * 4


@pytest.fixture
def day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Day:
    monkeypatch.setenv("T3CODE_THREAD_ID", ACTOR.thread_id)
    return Day(paths.resolve(), tmp_path)


def write(day: Day, folder: Path, text: str) -> str:
    (folder / "settings").write_text(text)
    day.git(folder, "add", "settings")
    day.git(folder, "commit", "-qm", "settings")
    return day.head(folder)


def cleaned(day: Day) -> tuple[Path, str]:
    """A key is published. Then a branch starts, and after that the line takes the key out."""
    write(day, day.root, f"key={KEY}\n")
    there = day.folder("b1")
    line = write(day, day.root, "key=\n")
    day.publish(line)
    return there, line


def merge(day: Day, folder: Path, kept: str) -> str:
    """Both sides changed the file. Whoever merges writes this into it."""
    with pytest.raises(leak.LeakError):
        day.git(folder, "merge", "-q", "--no-edit", "main")
    return write(day, folder, kept)


def pushed(day: Day, tips: list[str], previous: str = "0" * 40) -> list[Match]:
    rows = "".join(
        f"x {tip} refs/heads/b{n} {previous}\n" for n, tip in enumerate(tips)
    )
    repo = Repository.at(day.root)
    out = push_selection(repo, "origin", rows.encode(), True, State(), shared=True)
    return WorkspaceScan(day.config).review(repo).inspect(out)


def bad_merge(day: Day, there: Path, how: str = "-s ours", *others: str) -> str:
    """The line has taken the key out. Whoever merges it keeps the file of the branch all the same."""
    if how == "-s ours":
        words = ("merge", "-q", "-s", "ours", "--no-edit")
        day.git(there, *words, *(others or ("main",)))
        return day.head(there)
    more = "more=1\n" if how == "own side and more" else ""
    return merge(day, there, f"key={KEY}\nport=1\n{more}")


@pytest.mark.parametrize("how", ["-s ours", "own side", "own side and more"])
@pytest.mark.parametrize("removal", ["the key", "the file"])
def test_what_a_merge_brings_back_is_found(day: Day, how: str, removal: str) -> None:
    there, line = cleaned(day)
    if removal == "the file":
        day.git(day.root, "rm", "-q", "settings")
        day.git(day.root, "commit", "-qm", "no settings")
        day.publish(line := day.head(day.root))
    if how != "-s ours":
        write(day, there, f"key={KEY}\nport=1\n")
    bad = bad_merge(day, there, how)
    tip = day.commit(there, "later")
    # Pushed as a new branch, pushed onto the line, and what a release takes along.
    for found in (pushed(day, [tip]), pushed(day, [tip], line)):
        assert [(m.commit, m.brought_back, m.hit.path) for m in found] == [
            (bad[:12], True, "settings")
        ]
    rules = leak.Ruleset.local(leak.Denylist.empty())
    said, _ = release_check.history(Repository.at(day.root), line, tip, rules)
    assert len(said) == 1 and " at settings:1:" in said[0]
    report = land.land_branch(day.config, day.root, ACTOR, "b1", apply=True)
    assert report["verdict"] == "BLOCKED" and report["leak_hits"]
    assert day.head(day.root) == line
    # One more commit that takes it out again is enough.
    write(day, there, "key=\nport=1\n")
    assert pushed(day, [day.head(there)], line) == []
    assert land.land_branch(day.config, day.root, ACTOR, "b1", apply=True)["applied"]


@pytest.mark.parametrize("before", ["any merge", "one that has the key", "two"])
def test_a_branch_that_is_published_already_brings_nothing_back_either(
    day: Day, before: str
) -> None:
    """The remote has the key on this branch. It was on the line too, and somebody took it out there.

    Nobody told the push where the line is. With `two` it takes the line in twice, once before that and once after.
    """
    if before == "any merge":
        there, _ = cleaned(day)
        published = write(day, there, f"key={KEY}\nport=1\n")
    else:
        day.publish(write(day, day.root, f"key={KEY}\nport=1\n"))
        there = day.folder("b1")
        published = day.commit(there, "mine")
        day.publish(day.commit(day.root, "more"))
        day.git(there, "merge", "-q", "--no-edit", "main")
        if before == "one that has the key":
            published = day.head(there)
        day.publish(write(day, day.root, "key=\n"))
    bad = bad_merge(day, there)
    (found,) = pushed(day, [bad], published)
    assert (found.commit, found.brought_back) == (bad[:12], True)


@pytest.mark.parametrize("how", ["into the line", "two at once"])
def test_it_does_not_matter_which_side_of_a_merge_had_the_key(
    day: Day, how: str
) -> None:
    older = day.folder("b0")
    day.commit(older, "older")
    there, line = cleaned(day)
    write(day, there, f"key={KEY}\nport=1\n")
    if how == "two at once":
        bad = bad_merge(day, there, "-s ours", "b0", "main")
    else:
        words = ("merge", "-q", "-X", "theirs", "--no-edit", "b1")
        day.git(day.root, *words)
        bad = day.head(day.root)
    assert [m.commit for m in pushed(day, [bad], line)] == [bad[:12]]


@pytest.mark.parametrize("merged", [False, True])
def test_a_branch_from_before_a_removal_is_no_reason_to_stop(
    day: Day, merged: bool
) -> None:
    """The next merge keeps the removal."""
    there, line = cleaned(day)
    first = tip = day.commit(there, "mine")
    if merged:
        day.git(there, "merge", "-q", "--no-edit", "main")
        tip = day.commit(there, "later")
        assert pushed(day, [tip], line) == []
    assert pushed(day, [tip]) == pushed(day, [first, tip]) == []
    assert land.land_branch(day.config, day.root, ACTOR, "b1", apply=True)["applied"]
    assert KEY not in (day.root / "settings").read_text()


def text(first: str = "", key: str = "", last: str = "") -> str:
    """Three places in one file, so far from each other that Git merges changes of them by itself."""
    return ("\n" * 9).join((first, key, last)) + "\n"


@pytest.mark.parametrize(
    "whose", ["the line", "the line, again", "a branch below", "a branch below, again"]
)
@pytest.mark.parametrize("both", [False, True], ids=["one side", "both sides"])
def test_what_is_still_there_was_not_brought_back(
    day: Day, whose: str, both: bool
) -> None:
    """Somebody approved the key on a machine of their own, and published it. `both` changed the file afterwards."""
    line_has, branch_has = "", ""
    if whose == "a branch below, again":
        # Both parted long after that.
        day.publish(write(day, day.root, text("0", KEY, "0")))
    day.publish(write(day, day.root, text("0", "", "0")))
    if not whose.startswith("a branch below"):
        day.publish(write(day, day.root, text("0", KEY, "0")))
        line_has = branch_has = KEY
    there = day.folder("b1")
    if whose == "the line, again":
        day.publish(write(day, day.root, text("0", "", "0")))
        day.commit(there, "first")
        day.git(there, "merge", "-q", "--no-edit", "main")
        day.publish(write(day, day.root, text("0", KEY, "0")))
        branch_has = ""
    elif whose.startswith("a branch below"):
        branch_has = KEY
        below = write(day, there, text("0", KEY, "0"))
        day.git(day.root, "update-ref", "refs/remotes/origin/b1", below)
    day.commit(there, "mine")
    day.publish(day.commit(day.root, "after"))
    if both:
        write(day, there, text("0", branch_has, "mine"))
        day.publish(write(day, day.root, text("theirs", line_has, "0")))
    day.git(there, "merge", "-q", "--no-edit", "main")
    first, last = ("theirs", "mine") if both else ("0", "0")
    assert (there / "settings").read_text() == text(first, KEY, last)
    assert pushed(day, [day.head(there)]) == []


def test_a_finding_is_named_by_the_commit_that_made_the_change_if_there_is_one(
    day: Day, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def said() -> str:
        words = ["leak", "scan", "--range", f"{line}..{day.head(there)}"]
        assert harness_cli.main(words) == 3
        return capsys.readouterr().out

    there, line = cleaned(day)
    monkeypatch.chdir(there)
    day.git(there, "merge", "-q", "-s", "ours", "--no-edit", "main")
    found = "token.github at settings:1:5"
    named = f"commit {day.head(there)[:12]}"
    assert f"{named} (a merge that brought it back)  {found}" in said()
    write(day, there, "key=\n")
    again = write(day, there, f"key={KEY}\n")
    day.commit(there, "later")
    assert f"commit {again[:12]}  {found}" in said()


def test_only_a_merge_asks_more_and_for_many_branches_as_much_as_for_one(
    day: Day,
) -> None:
    def asked(tips: list[str]) -> tuple[list[str], int]:
        with patch.object(repository, "git", wraps=repository.git) as calls:
            found = pushed(day, tips)
        return [call.args[1] for call in calls.call_args_list], len(found)

    there, _ = cleaned(day)
    plain, found = asked([day.commit(there, "mine")])
    assert found == 0 and "merge-base" not in plain and plain.count("rev-list") == 1
    day.git(there, "merge", "-q", "-s", "ours", "--no-edit", "main")
    bad = day.head(there)
    many = [
        day.git(day.root, "commit-tree", f"{bad}^{{tree}}", "-p", bad, "-m", str(n))
        for n in range(30)
    ]
    one = asked(many[:1])
    more = ["merge-base", "rev-list", "diff-tree"]
    assert one[1] == 1 and sorted(one[0]) == sorted([*plain, *more])
    # The key is one file in all of them, so it is one finding.
    assert asked(many) == one
    # If the remote has nothing yet, whoever brought the key is in the push too.
    day.git(day.root, "update-ref", "-d", LINE)
    whole, found = asked(many[:1])
    assert found == 1 and sorted(whole) == sorted(plain)


@pytest.mark.parametrize("first", ["the older one", "the line"])
def test_a_branch_from_before_the_key_hides_nothing(day: Day, first: str) -> None:
    """The branch takes in another one too, and that one started before the key was there."""
    older = day.folder("b0")
    day.commit(older, "older")
    there, _ = cleaned(day)
    mine = day.commit(there, "mine")
    if first == "the older one":
        day.git(there, "merge", "-q", "--no-edit", "b0")
    bad = bad_merge(day, there)
    if first == "the line":
        day.git(there, "merge", "-q", "--no-edit", "b0")
    tip = day.commit(there, "later")
    for previous in ("0" * 40, mine):
        assert [m.commit for m in pushed(day, [tip], previous)] == [bad[:12]]
    # The older one takes the line in as well, and goes out in the same push.
    day.git(older, "merge", "-q", "--no-edit", "main")
    both = [tip, day.head(older)]
    for tips in (both, both[::-1]):
        assert [m.commit for m in pushed(day, tips)] == [bad[:12]]


def test_two_branches_in_one_push_do_not_answer_for_each_other(day: Day) -> None:
    """Both take the line in. One of them keeps the key, and only that one is named."""
    there, _ = cleaned(day)
    good = day.folder("b2", "b1")
    day.commit(good, "good")
    day.git(good, "merge", "-q", "--no-edit", "main")
    both = [bad_merge(day, there), day.head(good)]
    for tips in (both, both[::-1]):
        assert [m.commit for m in pushed(day, tips)] == [both[0][:12]]
    # It takes the key out again. A branch from before still has it, as the remote does, and has no merge.
    write(day, there, "key=\n")
    before = day.folder("b3", day.git(day.root, "rev-parse", "main~1"))
    both = [day.head(there), day.commit(before, "before")]
    for tips in (both, both[::-1]):
        assert pushed(day, tips) == []


@pytest.mark.parametrize("known", [False, True])
def test_a_key_that_a_release_took_out_is_not_brought_back(
    day: Day, known: bool
) -> None:
    """The branch is published already. Which other branches the remote has, nobody told the push."""
    before = write(day, day.root, f"key={KEY}\n")
    day.publish(before)
    there = day.folder("b1")
    release = day.folder("release")
    taken = write(day, release, "key=\n")
    if known:
        day.git(day.root, "update-ref", "refs/remotes/origin/release", taken)
    day.git(day.root, "symbolic-ref", "refs/remotes/origin/HEAD", LINE)
    day.git(there, "merge", "-q", "--no-ff", "-s", "ours", "--no-edit", "release")
    bad = day.head(there)
    assert [m.commit for m in pushed(day, [bad], before)] == [bad[:12]]


@pytest.mark.parametrize("how", ["all of it", "a part", "only another name"])
def test_a_key_that_goes_into_another_file_is_found(day: Day, how: str) -> None:
    """The line takes the key out of the file it knows. Git merges both without a word."""
    there, line = cleaned(day)
    if how == "only another name":
        day.git(there, "mv", "settings", "more")
    else:
        (there / "settings").write_text("key=\n")
        (there / "more").write_text(f"key={KEY}\n" + "port=1\n" * (how == "a part"))
    day.git(there, "add", "-A")
    day.git(there, "commit", "-qm", "split")
    split = day.head(there)
    tip = day.commit(there, "later")
    assert [(m.commit, m.hit.path) for m in pushed(day, [tip])] == [
        (split[:12], "more")
    ]
    report = land.land_branch(day.config, day.root, ACTOR, "b1", apply=True)
    assert report["verdict"] == "BLOCKED" and day.head(day.root) == line
    # If it was published there all the same, the remote has it on that branch, but still not on the line.
    assert pushed(day, [bad_merge(day, there)], tip) == []
    report = land.land_branch(day.config, day.root, ACTOR, "b1", apply=True)
    assert report["verdict"] == "BLOCKED" and day.head(day.root) == line


def test_what_a_branch_has_moved_and_published_was_not_brought_back(day: Day) -> None:
    """Somebody approved the key in its new file. The line took it out of the old one, and changed both."""

    def both(folder: Path, settings: str, more: str) -> str:
        (folder / "more").write_text(more)
        day.git(folder, "add", "more")
        return write(day, folder, settings)

    day.publish(both(day.root, text("0", KEY, "0"), text("0", "-", "0")))
    there = day.folder("b1")
    below = both(there, text("mine", "-", "0"), text("0", KEY, "0"))
    day.git(day.root, "update-ref", "refs/remotes/origin/b1", below)
    day.publish(both(day.root, text("0", "-", "0"), text("0", "-", "theirs")))
    day.git(there, "merge", "-q", "--no-edit", "main")
    assert (there / "more").read_text() == text("0", KEY, "theirs")
    assert pushed(day, [day.head(there)]) == []


def test_an_approval_holds_for_the_file_it_was_given_for(
    day: Day, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Whoever changes a file may not take what is approved in there along into another one, and is told why."""
    why = (
        "The same text is now in another file, and an approval holds for one file only."
    )

    def said(*words: str) -> str:
        assert harness_cli.main(["leak", "scan", *words]) == 3
        out = capsys.readouterr().out
        assert "settings" not in out and out.count("token.github") == 1
        return out

    line = write(day, day.root, f"key={KEY}\n")
    day.publish(line)
    there = day.folder("b1")
    monkeypatch.chdir(there)
    (there / "readme").write_text(f"key={KEY}\n")
    day.git(there, "add", "readme")
    assert why not in said("--staged")
    (there / "settings").write_text(f"key={KEY}\nport=1\n")
    day.git(there, "add", "settings")
    assert why in said("--staged")
    day.git(there, "commit", "-qm", "both")
    assert why in said("--range", f"{line}..b1")


def test_an_archive_that_a_merge_only_keeps_is_no_change(day: Day) -> None:
    """Whoever changes an archive is asked each time. Whoever merges one and keeps their own has changed nothing."""

    def pack(folder: Path, note: str) -> str:
        with ZipFile(folder / "table.xlsx", "w") as archive:
            archive.writestr("note.txt", note)
        day.git(folder, "add", "table.xlsx")
        day.git(folder, "commit", "-qm", "table")
        return day.head(folder)

    day.publish(pack(day.root, "nothing yet"))
    brought = day.folder("b0")
    below = pack(brought, KEY)
    day.git(day.root, "update-ref", "refs/remotes/origin/b0", below)
    day.publish(pack(day.root, f"{KEY} on the line"))
    kept = day.folder("b1")
    day.publish(pack(day.root, "taken out"))
    # One branch had it by itself, and that is published. The other one keeps what the line has taken out.
    assert pushed(day, [bad_merge(day, brought)]) == []
    bad = bad_merge(day, kept)
    found = {(m.hit.path, m.commit, m.brought_back) for m in pushed(day, [bad])}
    assert found == {(f"table.xlsx{at}", bad[:12], True) for at in ("", "!note.txt")}
    day.git(kept, "rm", "-q", "table.xlsx")
    day.git(kept, "commit", "-qm", "gone")
    assert pushed(day, [day.head(kept)]) == []
    # The same table, and only another mode.
    day.git(brought, "update-index", "--chmod=+x", "table.xlsx")
    day.git(brought, "commit", "-qm", "mode")
    assert pushed(day, [day.head(brought)]) == []


def test_whoever_reads_that_it_came_back_is_not_told_that_it_moved(day: Day) -> None:
    """The same key is in a second file too. Both sides have changed that one, and it still has the key."""

    def both(folder: Path, settings: str, port: str) -> str:
        (folder / "more").write_text(f"key={KEY}\nport={port}\n")
        day.git(folder, "add", "more")
        return write(day, folder, settings)

    day.publish(both(day.root, f"key={KEY}\n", "0"))
    there = day.folder("b1")
    both(there, f"key={KEY}\nport=1\n", "mine")
    day.publish(both(day.root, "key=\n", "theirs"))
    (found,) = pushed(day, [bad_merge(day, there)])
    assert found.brought_back and not found.moved and found.hit.path == "settings"
