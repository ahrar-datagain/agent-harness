"""A refused landing says what is so in the repository, and the way on works.

Every command that a refusal names is run here as it is printed.
"""

import ast
import json
import os
import shlex
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import land, parity, paths, radar, work
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

ACTOR = radar.Actor("writer", "codex", True)
Asks = Callable[..., dict[str, Any]]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    ).stdout.strip()


def commit(repo: Path, path: str, value: str) -> str:
    (repo / path).write_text(value + "\n")
    git(repo, "add", "--", path)
    git(repo, "commit", "-qm", f"{path} {value}")
    return git(repo, "rev-parse", "HEAD")


def named(repo: Path) -> None:
    git(repo, "config", "user.email", "user@example.org")
    git(repo, "config", "user.name", "Writer")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A root on `main`, and `topic` with one commit more."""
    repo = tmp_path / "root"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    named(repo)
    for n in range(3):
        commit(repo, "a.py", f"A = {n}")
    git(repo, "checkout", "-qb", "topic")
    commit(repo, "b.py", "B = 1")
    git(repo, "checkout", "-q", "main")
    return repo


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "writer")
    return paths.resolve()


@pytest.fixture
def asks(
    cfg: paths.HarnessPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Asks:
    """Type a landing, once for the text and once for the object. Both say the same."""

    def ask(repo: Path, *words: str, status: int = 3) -> dict[str, Any]:
        monkeypatch.chdir(repo)
        typed = ["land", *words, "--workspace", str(repo)]
        capsys.readouterr()
        text = ""
        if status:
            assert harness_cli.main(typed) == status, capsys.readouterr()
            text, wrong = capsys.readouterr()
            assert "error code=" not in wrong
        assert harness_cli.main([*typed, "--json"]) == status, capsys.readouterr()
        report = json.loads(capsys.readouterr().out)
        if status:
            assert report["verdict"] == "BLOCKED" and not report["ok"], report
            assert report["applied"] is False
            assert all(reason in text for reason in report["reasons"])
        return report

    return ask


def command(said: str) -> list[str]:
    """The Git command in a sentence, as somebody would paste it."""
    words = next(part for part in said.split("`")[1::2] if part.startswith("git -C"))
    return shlex.split(words)


def follow(said: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_ALLOW_PROTOCOL": "file"}
    return subprocess.run(
        command(said), capture_output=True, text=True, timeout=20, env=env, check=False
    )


def loose(repo: Path, oid: str) -> Path:
    return repo / ".git/objects" / oid[:2] / oid[2:]


def test_a_source_without_a_common_commit(root: Path, asks: Asks) -> None:
    git(root, "checkout", "-q", "--orphan", "other")
    commit(root, "c.py", "C = 1")
    git(root, "checkout", "-q", "main")
    said = asks(root, "other")
    head = git(root, "rev-parse", "HEAD")
    assert said["code"] == "no_merge_base"
    assert said["apply_error"] == (
        f"other and HEAD have no common commit. Make a branch from {head[:12]}, bring the"
        " commits onto it with `git cherry-pick`, and land that branch."
    )
    git(root, "branch", "anew", head[:12])
    git(root, "checkout", "-q", "anew")
    git(root, "cherry-pick", "--strategy-option=theirs", "other")
    git(root, "checkout", "-q", "main")
    assert asks(root, "anew", status=0)["verdict"] == "READY"


@pytest.mark.parametrize("depth", [1, 3], ids=["fork cut off", "fork there"])
def test_a_shallow_root_is_refused_with_the_one_command(
    root: Path, tmp_path: Path, asks: Asks, depth: int
) -> None:
    commit(root, "a.py", "A = 3")
    cut = tmp_path / "cut"
    url = f"file://{root}"
    git(root, "clone", "-q", f"--depth={depth}", "--no-single-branch", url, str(cut))
    named(cut)
    git(cut, "branch", "topic", "origin/topic")
    fetch = f"Run `git -C {cut} fetch --unshallow`."
    if depth == 1:
        said = asks(cut, "topic")
        assert said["code"] == "history_cut"
        assert said["apply_error"] == (
            "The history here is cut (a shallow clone), and the commit that topic shares"
            f" with refs/remotes/origin/main is not in it. {fetch}"
        )
    else:
        # The preview judges the source, and says that a landing would stop.
        reason = (
            "Cannot verify the root or its cached line: the history here is cut (a"
            f" shallow clone). {fetch}"
        )
        preview = asks(cut, "topic", status=0)
        assert preview["verdict"] == "READY"
        assert f"A landing would stop now: {reason}" in preview["warnings"]
        said = asks(cut, "topic", "--apply", "--keep")
        assert said["reasons"] == [reason]
    assert follow(said["reasons"][0]).returncode == 0
    preview = asks(cut, "topic", status=0)
    assert not [w for w in preview["warnings"] if w.startswith("A landing would")]
    assert asks(cut, "topic", "--apply", "--keep", status=0)["applied"]


@pytest.mark.parametrize("what", ["missing commit", "closed folder"])
def test_a_history_that_git_cannot_read_is_not_called_absent(
    root: Path, asks: Asks, what: str
) -> None:
    first = git(root, "rev-parse", "topic")
    git(root, "checkout", "-q", "topic")
    tip = commit(root, "b.py", "B = 2")
    git(root, "checkout", "-q", "main")
    commit(root, "c.py", "C = 1")
    lost = loose(root, first if what == "missing commit" else tip)
    aside = root.parent / "aside"
    if what == "missing commit":
        lost.rename(aside)
    elif os.geteuid() == 0:
        pytest.skip("nothing is closed to this user")
    else:
        lost.parent.chmod(0)
    try:
        for more in ((), ("--apply", "--keep")):
            said = asks(root, "topic", *more)
            assert said["code"] == "git_cannot_read"
            assert said["apply_error"] == (
                "Git cannot read a part of the history here: an object is missing or"
                f" cannot be opened. `git -C {root} fsck --connectivity-only` names it."
            )
        looked = follow(said["apply_error"])
        assert (lost.name in looked.stdout + looked.stderr) or lost.parent.name in (
            looked.stderr
        )
    finally:
        if what == "missing commit":
            aside.rename(lost)
        else:
            lost.parent.chmod(0o755)
    assert asks(root, "topic", "--apply", "--keep", status=0)["applied"]


def test_a_name_that_is_not_there_is_said_with_what_was_looked_for(
    root: Path, asks: Asks
) -> None:
    absent = "1234567890" * 4
    for words, code, said in (
        (["nope"], "invalid_source", "root has no branch, commit or checkout 'nope'."),
        (
            [absent],
            "invalid_source",
            f"Commit {absent} is not in root. Fetch it with a name, also if you have fetched it before:"
            " `git fetch ADDRESS +SOURCE:refs/heads/NAME`. Git can lose one without.",
        ),
        (
            ["topic:"],
            "invalid_source",
            "'topic:' is a tree in root, not a commit.",
        ),
        (
            ["topic", "--into", "nowhere"],
            "invalid_target",
            "root has no branch or commit 'nowhere'.",
        ),
        (
            ["topic", "--repo", "web"],
            "repo_not_found",
            "root has no repository 'web'. It has root.",
        ),
    ):
        for more in ([], ["--apply"]):
            report = asks(root, *words, *more)
            assert (report["code"], report["apply_error"]) == (code, said)


@pytest.mark.parametrize(
    ("silent", "apply"),
    [("merge-base", False), ("rev-list", True), ("a longer one", True)],
)
def test_git_that_does_not_answer_is_said_to_be_silent(
    root: Path, asks: Asks, silent: str, apply: bool
) -> None:
    commit(root, "c.py", "C = 1")
    head = git(root, "rev-parse", "HEAD")
    run = land._run_git  # pyright: ignore[reportPrivateUsage]

    def slow(repo: Path, args: list[str], *, timeout: int = 15) -> Any:
        if args[0] == silent:
            raise subprocess.TimeoutExpired(["git", "-C", str(repo), *args], timeout)
        return run(repo, args, timeout=timeout)

    read = parity.read

    def long(repo: Path, *args: str, **named: Any) -> bytes:
        if silent == "a longer one" and args[0] == "diff-tree":
            raise HarnessError("leak_git_failed", detail={"reason": "timeout"})
        return read(repo, *args, **named)

    with patch.object(land, "_run_git", slow), patch.object(parity, "read", long):
        said = asks(root, "topic", *(["--apply", "--keep"] if apply else []))
    assert said["code"] == "git_no_answer"
    asked, limit = (f" `git {silent}`", 15) if "-" in silent else ("", 120)
    assert said["apply_error"].startswith(
        f"Git did not answer{asked} in {str(root)!r} within {limit} seconds. Nothing was"
        " changed."
    )
    assert git(root, "rev-parse", "HEAD") == head
    assert asks(root, "topic", "--apply", "--keep", status=0)["applied"]


def test_a_preview_in_a_partial_clone_fetches_nothing_and_names_what_does(
    root: Path, tmp_path: Path, asks: Asks
) -> None:
    git(root, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "clone"
    git(root, "clone", "-q", "--filter=blob:none", f"file://{root}", str(clone))
    named(clone)

    def absent() -> int:
        listed = git(clone, "rev-list", "--objects", "--missing=print", "origin/topic")
        return sum(line.startswith("?") for line in listed.splitlines())

    before = absent()
    assert before
    # A silent fetch made the second answer another one.
    for more in ((), (), ("--apply",)):
        said = asks(clone, "origin/topic", *more)
        assert said["reasons"] == [
            "The content of 'b.py' is not here, so these commits could not be scanned for"
            " secrets. This clone is a partial one. Run"
            f" `git -C {clone} fetch --refetch --no-filter origin topic`."
        ]
        # It stops the landing, and is no finding.
        assert said["leak_hits"] == [] and absent() == before
    assert follow(said["reasons"][0]).returncode == 0
    assert asks(clone, "origin/topic", "--apply", status=0)["applied"]


@pytest.mark.parametrize("ours", [True, False], ids=["in it", "beside it"])
def test_an_item_with_a_link_makes_no_preview_ask_the_remote(
    cfg: paths.HarnessPaths,
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    asks: Asks,
    ours: bool,
) -> None:
    """The close reads where a link leads, in another place than the landing itself."""
    git(root, "config", "uploadpack.allowFilter", "true")
    if not ours:
        # The item's file is on the root already, and the landing brings another one.
        (root / "link").symlink_to("a.py")
        git(root, "add", "link")
        git(root, "commit", "-qm", "link")
    git(root, "checkout", "-q", "topic")
    if ours:
        (root / "link").symlink_to("a.py")
        git(root, "add", "link")
        git(root, "commit", "-qm", "link")
    git(root, "checkout", "-q", "main")
    clone = tmp_path / "clone"
    git(root, "clone", "-q", "-n", "--filter=blob:none", f"file://{root}", str(clone))
    named(clone)
    item = work.start_work(
        cfg, clone, ACTOR, title="Link", offline=True, raw_files=["link"]
    )["item"]["id"]
    trace = tmp_path / "trace"

    def absent() -> set[str]:
        listed = git(clone, "rev-list", "--objects", "--missing=print", "origin/topic")
        return {line for line in listed.splitlines() if line.startswith("?")}

    before = absent()
    assert before
    # Every Git process writes down what it was started for, also one started by Git.
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    for more in ((), ("--apply", "--keep")):
        said = asks(clone, "origin/topic", "--work", item, *more)
        assert "is not here" in said["reasons"][0], said
        assert "fetch --refetch --no-filter origin topic" in said["reasons"][0]
    started = [
        json.loads(line)["argv"]
        for line in trace.read_text().splitlines()
        if '"event":"start"' in line
    ]
    assert len(started) > 10
    assert not [argv for argv in started if {"fetch", "fetch-pack"} & set(argv)]
    monkeypatch.delenv("GIT_TRACE2_EVENT")
    assert absent() == before


STARTS = {"run", "Popen", "call", "check_call", "check_output", "getoutput"}


def test_no_question_to_git_is_asked_without_the_offline_environment() -> None:
    """One that forgets it fetches in a partial clone, from wherever it is called."""
    core = Path(land.__file__).parent
    asked = 0
    forgotten: list[str] = []
    for path in sorted(core.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            module, _, starts = ast.unparse(node.func).partition(".")
            if module != "subprocess" or starts not in STARTS:
                continue
            command = ast.unparse(node.args[0])
            if command.startswith(("['git'", "[executable")):
                asked += 1
                if not any(word.arg == "env" for word in node.keywords):
                    forgotten.append(f"{path.relative_to(core)}:{node.lineno}")
    assert asked > 20 and not forgotten


def test_every_comparison_says_what_it_does_with_submodules() -> None:
    """Without it a setting of the clone decides what a gate gets to see."""
    core = Path(land.__file__).parent
    compares = {"diff", "diff-tree", "diff-index", "diff-files", "--porcelain=v1"}
    asks = ("run", "Popen", "read", "git", "_git", "_run_git")

    def words(node: ast.AST) -> Iterator[str]:
        """What is written in this call itself, and not in one that is inside it."""
        for part in ast.iter_child_nodes(node):
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                yield part.value
            elif isinstance(part, ast.Name) and part.id in ("_RAW", "_EVERY"):
                yield part.id
            elif not isinstance(part, ast.Call):
                yield from words(part)

    asked = 0
    silent: list[str] = []
    for path in sorted(core.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func).rpartition(".")[2]
            said = set(words(node))
            if name not in asks or not compares & said or "worktree" in said:
                continue
            asked += 1
            if not any(
                x in ("_RAW", "_EVERY") or "ignore-submodules" in x for x in said
            ):
                silent.append(f"{path.relative_to(core)}:{node.lineno}")
    assert asked > 10 and not silent


def test_content_that_is_lost_stops_a_landing_and_is_no_secret(
    root: Path, asks: Asks
) -> None:
    lost = loose(root, git(root, "rev-parse", "topic:b.py"))
    aside = root.parent / "aside"
    lost.rename(aside)
    said = asks(root, "topic", "--apply", "--keep")
    assert said["reasons"] == [
        "The content of 'b.py' is not here, so these commits could not be scanned for"
        f" secrets. `git -C {root} fsck --connectivity-only` names what is missing."
    ]
    assert said["leak_hits"] == []
    looked = follow(said["reasons"][0])
    assert lost.parent.name + lost.name in looked.stdout + looked.stderr
    aside.rename(lost)
    assert asks(root, "topic", "--apply", "--keep", status=0)["applied"]


def test_a_check_that_lacks_a_file_beside_the_landing_names_it(
    root: Path, asks: Asks
) -> None:
    commit(root, "page.ts", 'fetch("/users")')
    lost = loose(root, git(root, "rev-parse", "main:page.ts"))
    aside = root.parent / "aside"
    lost.rename(aside)
    said = asks(root, "topic", "--check-callers", "--apply", "--keep")
    assert (said["code"], said["reasons"]) == (
        "git_object_missing",
        [
            f"The content of 'page.ts' in {root.name} is not here, so not every check"
            f" could be made. Nothing was changed. `git -C {root} fsck"
            " --connectivity-only` names what is missing."
        ],
    )
    aside.rename(lost)
    assert asks(root, "topic", "--check-callers", "--apply", "--keep", status=0)["ok"]


@pytest.mark.parametrize("edited", [False, True], ids=["as left", "edited since"])
def test_a_refused_fast_forward_names_what_it_left_and_how_to_undo_it(
    root: Path, asks: Asks, cfg: paths.HarnessPaths, edited: bool
) -> None:
    commit(root, "gone.py", "G = 1")
    commit(root, "kept.py", "K = 1")
    git(root, "checkout", "-q", "topic")
    git(root, "merge", "-q", "--no-edit", "main")
    (root / "a.py").write_text("A = 9\n")
    git(root, "rm", "-q", "gone.py")
    git(root, "commit", "-qam", "all three kinds")
    git(root, "checkout", "-q", "main")
    (root / "kept.py").write_text("somebody's own\n")
    before = git(root, "status", "--porcelain")
    lock = root / ".git/refs/heads/main.lock"
    lock.touch()
    (first,) = land.land_branch(cfg, root, ACTOR, "topic", apply=True, cleanup=False)[
        "reasons"
    ]
    head, tip = (git(root, "rev-parse", name) for name in ("HEAD", "topic"))
    assert head != tip and first.startswith("Git refused the fast-forward: ")
    assert "main.lock': File exists. Git had written the files before that" in first
    undo = f"git -C {root} read-tree -m -u {tip} HEAD"
    assert first.endswith(
        " they are staged: 'a.py', 'b.py', 'gone.py'. Remove the cause, undo that with"
        f" `{undo}` and run the same landing again."
    )
    assert git(root, "status", "--porcelain") != before
    if edited:
        (root / "a.py").write_text("somebody works here\n")
        left = git(root, "status", "--porcelain")
        assert follow(first).returncode
        assert git(root, "status", "--porcelain") == left
        assert (root / "a.py").read_text() == "somebody works here\n"
        return
    lock.unlink()
    assert follow(first).returncode == 0
    assert git(root, "status", "--porcelain") == before
    assert (root / "kept.py").read_text() == "somebody's own\n"
    assert asks(root, "topic", "--apply", "--keep", status=0)["applied"]
    assert (root / "kept.py").read_text() == "somebody's own\n"


def test_a_preview_says_what_would_stop_a_landing_now(root: Path, asks: Asks) -> None:
    (root / "a.py").write_text("A = 5\n")
    git(root, "add", "a.py")
    reason = "Root index has staged changes. Retry after they are committed."
    preview = asks(root, "topic", status=0)
    assert preview["verdict"] == "READY"
    assert f"A landing would stop now: {reason}" in preview["warnings"]
    assert asks(root, "topic", "--apply", "--keep")["reasons"] == [reason]


def test_one_place_knows_whether_a_history_is_cut(root: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-q", str(linked), "topic")
    apart = tmp_path / "apart"
    store = f"--separate-git-dir={tmp_path / 'store'}"
    git(root, "clone", "-q", store, str(root), str(apart))
    with patch.object(parity, "read", wraps=parity.read) as asked:
        assert [parity.history_cut(x) for x in (root, linked, apart)] == [False] * 3
        # Only where the store is no folder of the root checkout.
        assert asked.call_count == 1
    for repo in (root, apart):
        at = Path(git(repo, "rev-parse", "--absolute-git-dir"))
        (at / "shallow").write_text(git(repo, "rev-parse", "HEAD") + "\n")
    assert [parity.history_cut(x) for x in (root, linked, apart)] == [True] * 3
