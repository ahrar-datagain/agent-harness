"""A machine with an older Git than the harness needs: `doctor` says it beforehand, and whatever fails says it then."""

import io
import json
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import probes
from harness_core import (
    colophon_tickets,
    git_version,
    landed_sources,
    merge_preview,
    parity,
    paths,
    proof_plan,
    radar,
    unit_board,
    work,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import git

LINE = "refs/remotes/origin/main"
WRITER = radar.Actor("author", "codex", True)
OLD, NEW = "2.43.0", git_version.NEEDED

type Says = Callable[..., None]


@pytest.fixture
def git_is(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Says:
    """A Git of this version, which cannot do one of the things that the real one here can."""
    real = shutil.which("git")
    assert real

    def put(version: str, cannot: str = "no-such-command") -> None:
        folder = tmp_path / "fake-git"
        folder.mkdir(exist_ok=True)
        (folder / "git").write_text(
            f"""#!/bin/sh
if test "$*" = --version; then echo "{version}"; exit 0; fi
for word do
  if test "$word" = {cannot}; then echo "fatal: unknown" >&2; exit 128; fi
done
exec {real} "$@"
"""
        )
        (folder / "git").chmod(0o700)
        monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")

    return put


@pytest.fixture
def config(
    isolated_agent_environment: None, monkeypatch: pytest.MonkeyPatch
) -> paths.HarnessPaths:
    def offline(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
        return colophon_tickets.ColophonStatus(False, False, False, reason="offline")

    monkeypatch.setattr(colophon_tickets, "whoami", offline)
    return paths.resolve()


def repository(repo: Path) -> Path:
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "writer@example.org")
    change(repo, "1\n2\n3\n4\n5\n")
    git(repo, "update-ref", LINE, "HEAD")
    return repo


def change(repo: Path, text: str) -> str:
    (repo / "item").write_text(text)
    git(repo, "add", "--", "item")
    git(repo, "commit", "-qm", "change")
    return git(repo, "rev-parse", "HEAD").decode().strip()


def close(
    config: paths.HarnessPaths, tmp_path: Path, first: Callable[[], None]
) -> dict[str, Any]:
    """A close that has to compare trees: the work goes on from a commit that is not on the line."""
    root, area = repository(tmp_path / "root"), tmp_path / "area"
    git(root, "worktree", "add", "-qb", "topic", str(area))
    change(area, "1\n2\n3\n4\nolder\n")
    wid = work.start_work(
        config, area, WRITER, title="update", raw_files=["item"], offline=True
    )["item"]["id"]
    change(area, "mine\n2\n3\n4\nolder\n")
    git(root, "update-ref", LINE, change(root, "mine\n2\n3\n4\n5\n"))
    first()
    return work.done_work(config, root, WRITER, work_id=wid)


@pytest.mark.parametrize(
    ("said", "version", "old"),
    [
        ("git version 2.43.0", "2.43.0", True),
        ("git version 2.53.9", "2.53.9", True),
        ("git version 2.9.5", "2.9.5", True),
        ("git version 2.39.5 (Apple Git-154)", "2.39.5", True),
        ("git version 2.47.1.windows.2", "2.47.1", True),
        (f"git version {NEW}", NEW, False),
        ("git version 2.54.0-rc0", "2.54.0-rc0", True),
        ("git version 2.54.0.rc2", "2.54.0.rc2", True),
        ("git version 2.54.0-rc1.windows.1", "2.54.0-rc1", True),
        ("git version 2.54", "2.54", False),
        ("git version 2.56.1", "2.56.1", False),
        ("git version 2.100.0", "2.100.0", False),
        ("git version 3.0.0-rc1", "3.0.0-rc1", False),
        ("something else", "", False),
    ],
)
def test_the_version_is_compared_by_its_numbers(
    git_is: Says, said: str, version: str, old: bool
) -> None:
    git_is(said)
    assert git_version.here() == version
    told = git_version.too_old()
    assert bool(told) == old
    if old:
        assert f"has Git {version}." in told and f"needs Git {NEW} or newer" in told
        assert git_version.how_to_get() in told


def test_the_version_is_asked_for_once_until_git_is_another_one(
    git_is: Says, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[object] = []
    run: Any = subprocess.run

    def counted(*args: Any, **more: Any) -> Any:
        started.append(args)
        return run(*args, **more)

    monkeypatch.setattr(subprocess, "run", counted)
    git_is(f"git version {OLD}")
    for _ in range(1000):
        assert git_version.too_old()
    assert len(started) == 1
    git_is(f"git version {NEW} (after an upgrade)")
    assert not git_version.too_old() and len(started) == 2


def test_a_git_that_fails_says_no_version(tmp_path: Path, git_is: Says) -> None:
    git_is(f"git version {OLD}")
    script = tmp_path / "fake-git/git"
    script.write_text(script.read_text().replace("exit 0", "exit 1"))
    assert git_version.here() == ""


def test_no_git_at_all_is_not_an_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))

    def never(*args: object, **more: object) -> None:
        raise AssertionError(args)

    monkeypatch.setattr(subprocess, "run", never)
    assert git_version.here() == git_version.too_old() == ""


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_how_to_get_a_newer_one_fits_the_system(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    monkeypatch.setattr("sys.platform", platform)
    assert ("brew install git" in git_version.how_to_get()) == (platform == "darwin")


# The first one has an answer of its own, the other one the general answer of a close.
@pytest.mark.parametrize("cannot", ["merge-tree", "rev-list"])
@pytest.mark.parametrize("version", [OLD, NEW])
def test_a_close_that_git_cannot_answer_says_which_one_it_needs(
    config: paths.HarnessPaths,
    tmp_path: Path,
    git_is: Says,
    version: str,
    cannot: str,
) -> None:
    closed = close(
        config, tmp_path, lambda: git_is(f"git version {version}", cannot=cannot)
    )
    assert not closed["ok"]
    issues = closed["decision"]["parity"]["issues"]
    said = [i["message"] for i in issues if i["code"] == "parity_scan_failed"]
    assert (f"has Git {OLD}." in " ".join(said)) == (version == OLD)
    # An old Git is only the first thing to look at, so the other way on is there too.
    assert "Check the repository and retry." in " ".join(said)
    assert any("fsck" in i["next_command"] for i in issues if i["message"] in said)


def test_an_old_git_that_can_do_it_is_not_refused(
    config: paths.HarnessPaths, tmp_path: Path, git_is: Says
) -> None:
    assert close(config, tmp_path, lambda: git_is(f"git version {OLD}"))["ok"]


@pytest.mark.parametrize("version", [OLD, NEW])
def test_a_comparison_and_the_board_name_it(
    isolated_agent_environment: None, tmp_path: Path, git_is: Says, version: str
) -> None:
    repo = repository(tmp_path / "root")
    git(repo, "switch", "-qc", "topic")
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    tip = change(repo, "1\n2\n3\n4\nmore\n")
    git(repo, "switch", "-q", "main")
    git_is(f"git version {version}", cannot="merge-tree")
    [answer] = merge_preview.compare(
        repo, [merge_preview.Merge(tip, base, (base,))], repo
    )
    assert answer.error == "merge_failed"
    # A clean-up that cannot tell whether a branch has all landed says it with its reason.
    why = landed_sources._missing(answer)  # pyright: ignore[reportPrivateUsage]
    assert why.startswith("Git could not say")
    assert (f"has Git {OLD}." in why) == (version == OLD)
    shown = unit_board.render(unit_board.observe(paths.resolve(), repo))
    assert "merge merge_failed" in shown
    assert shown.count(f"has Git {OLD}.") == (version == OLD)


@pytest.mark.parametrize("version", ["2.53.0", NEW])
def test_a_check_of_commits_that_cannot_be_set_up_names_it(
    isolated_agent_environment: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_is: Says,
    version: str,
) -> None:
    repo = repository(tmp_path / "root")
    git_is(f"git version {version}", cannot="hook")
    monkeypatch.chdir(repo)
    harness_cli.main(["leak", "protect", "--dry-run"])
    said = capsys.readouterr().out
    assert "This Git cannot run configured hooks." in said
    assert f"needs Git {NEW} or newer" in said and git_version.how_to_get() in said
    assert ("has Git 2.53.0." in said) == (version != NEW)


@pytest.mark.parametrize("version", [OLD, NEW])
def test_proof_that_git_cannot_read_names_it(git_is: Says, version: str) -> None:
    git_is(f"git version {version}")
    said = proof_plan.unread_tree()
    assert (f"has Git {OLD}." in said) == (version == OLD)
    assert "heck repository access." in said
    told = work._no_proof(  # pyright: ignore[reportPrivateUsage]
        "`harness verify item`",
        proof_plan.GIT_UNAVAILABLE,
        {"receipt_id": "rcpt-1"},
    )
    assert (f"has Git {OLD}." in told) == (version == OLD)
    # To run it again is of use only with the newer one.
    assert told.endswith(
        ("Then run" if version == OLD else "Run") + " `harness verify item`."
    )


@pytest.mark.parametrize("version", [OLD, NEW])
def test_a_landing_and_a_verification_name_it(
    tmp_path: Path, git_is: Says, version: str
) -> None:
    git_is(f"git version {version}")
    said = parity.unreadable(tmp_path)
    assert (f"has Git {OLD}." in said) == (version == OLD)
    # Nothing shows which of the two it is, so an old Git does not hide the other one.
    assert "an object is missing or cannot be opened" in said and "fsck" in said
    assert ("If that is not the reason," in said) == (version == OLD)


@pytest.mark.parametrize(
    ("said", "state"),
    [
        (f"git version {OLD}", "you"),
        (f"git version {NEW}", "ok"),
        ("something else", "unknown"),
    ],
)
def test_doctor_looks_at_it_beforehand(
    isolated_agent_environment: None,
    capsys: pytest.CaptureFixture[str],
    git_is: Says,
    said: str,
    state: str,
) -> None:
    git_is(said)
    assert probes.git_version_check().state == state
    harness_cli.main(["doctor", "--json"])
    [row] = [
        c
        for c in json.loads(capsys.readouterr().out)["checks"]
        if c["code"].startswith("git.version")
    ]
    assert row["state"] == state and NEW in row["message"]


@pytest.mark.parametrize("version", [OLD, NEW])
@pytest.mark.parametrize("ends", ["well", "with a status", "with an error", "unknown"])
def test_every_command_that_fails_names_an_old_git(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_is: Says,
    version: str,
    ends: str,
) -> None:
    def command(argv: object) -> int:
        if ends == "with an error":
            raise HarnessError("leak_git_failed")
        return {"well": 0, "with a status": 3, "unknown": 2}[ends]

    git_is(f"git version {version}")
    monkeypatch.setattr(harness_cli, "_dispatch", command)
    failed = ends in ("with a status", "with an error")
    assert (harness_cli.main(["anything"]) in (1, 3)) == failed
    told = capsys.readouterr()
    assert (f"harness: This machine has Git {OLD}." in told.err) == (
        version == OLD and failed
    )
    assert not told.out
    # These two say it themselves.
    assert harness_cli.main(["doctor"]) is not None
    assert "has Git" not in capsys.readouterr().err


def test_a_call_without_a_command_whose_output_is_gone_ends_quietly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Gone(io.StringIO):
        def write(self, s: str, /) -> int:
            raise BrokenPipeError

    monkeypatch.setattr("sys.stderr", Gone())
    assert harness_cli.main([]) == 1


def test_every_page_says_the_same_version_and_commands() -> None:
    """Whoever changes the number is told here where else it stands."""
    root = Path(__file__).resolve().parents[1]
    pages = [*root.glob("*.md"), *(root / "skills").rglob("*.md")]
    pages += [p for end in ("md", "txt") for p in (root / "docs").rglob("*." + end)]
    named: dict[str, set[str]] = {}
    for page in pages:
        for line in page.read_text().splitlines():
            # The table of reasons names the version in which each part came.
            if "git" in line.lower() and not line.startswith("| [2."):
                found = re.findall(r"(?<![\d.])2\.\d\d(?:\.\d+)?(?![\d.]*\d)", line)
                named.setdefault(page.name, set()).update(found)
    named = {page: versions for page, versions in named.items() if versions}
    assert {page: v for page, v in named.items() if v != {NEW}} == {}
    told = {"README.md", "AGENTS.md", "CONTRIBUTING.md", "setup-prompt.txt"}
    told |= {"parity.md", "mapped-verification.md", "protect-a-repository.md"}
    assert told <= named.keys()
    readme = (root / "README.md").read_text().splitlines()
    assert {git_version.ON_MACOS, *git_version.ON_UBUNTU} <= {*readme}
    prompt = (root / "docs/setup-prompt.txt").read_text()
    for way in (git_version.ON_MACOS, " && ".join(git_version.ON_UBUNTU)):
        assert way in prompt
    assert all(git_version.ELSEWHERE in text for text in (prompt, "\n".join(readme)))
