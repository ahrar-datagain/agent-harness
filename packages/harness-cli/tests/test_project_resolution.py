"""What belongs to this checkout and what still requires its owner's consent."""

import hashlib
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_cli import main
from harness_cli.project import OpenProject, open_project
from harness_core import terminal
from harness_core.errors import HarnessError

from .test_leak_cli import Repo

TENANT = hashlib.sha256(b"group").hexdigest()
PROJECT = hashlib.sha256(b"product").hexdigest()
MARKER = ".agent-harness/project.toml"
CONFIG = (
    'schema = "agent-harness/project/1"\n'
    f'tenant = "{TENANT}"\nid = "{PROJECT}"\n'
    '[gates]\nlocal = ["python -m pytest -q"]\n'
)


def configure(repo: Repo, text: str = CONFIG) -> Path:
    marker = repo.root / MARKER
    marker.parent.mkdir(exist_ok=True)
    repo.add(MARKER, text)
    repo.commit()
    return marker


def accept(prompt: str) -> str:
    return "y"


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    repo = Repo(tmp_path)
    for name in list(os.environ):
        if name.startswith(("GIT_", "XDG_")):
            monkeypatch.delenv(name)
    for key, value in repo.env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(repo.root)
    monkeypatch.setattr(terminal, "refusal", lambda: None)
    monkeypatch.setattr("builtins.input", accept)
    return repo


def enroll() -> OpenProject:
    p = open_project(approve=True)
    assert p.confirm_privacy()
    with p.enroll():
        pass
    return open_project()


def test_no_file_or_grant(checkout: Repo) -> None:
    with pytest.raises(HarnessError, match="project_missing"):
        open_project()
    configure(checkout)
    with pytest.raises(HarnessError, match="project_unapproved"):
        open_project()
    assert not (checkout.home / ".config").exists()


@pytest.mark.parametrize(
    "kind",
    [
        "dirty",
        "index",
        "draft",
        "stage_only",
        "deleted",
        "execute",
        "unmerged",
        "symlink",
        "parent",
        "hardlink",
        "fifo",
        "assumed",
        "sparse",
        "alias",
        "wrong_root",
        "index_redirect",
        "bad_schema",
        "not_hex",
        "shell",
        "multiple",
    ],
)
def test_untrusted_marker(
    checkout: Repo, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = checkout.root / MARKER
    other = checkout.home / "other"
    if kind in {"draft", "stage_only"}:
        file.parent.mkdir()
        file.write_text(CONFIG)
        if kind == "stage_only":
            checkout.git("add", "--", MARKER)
    elif kind in {"bad_schema", "not_hex", "shell", "multiple"}:
        old, new = {
            "bad_schema": ("project/1", "project/2"),
            "not_hex": (TENANT, "z" * 64),
            "shell": ("pytest -q", "pytest -q && exit 0"),
            "multiple": ('-q"]', '-q", "other"]'),
        }[kind]
        configure(checkout, CONFIG.replace(old, new))
    else:
        configure(checkout)
        if kind in {"dirty", "assumed", "sparse", "index"}:
            if kind in {"assumed", "sparse"}:
                flag = "--assume-unchanged" if kind == "assumed" else "--skip-worktree"
                checkout.git("update-index", flag, "--", MARKER)
            file.write_text(CONFIG + "# edited\n")
            if kind == "index":
                checkout.git("add", "--", MARKER)
                file.write_text(CONFIG)
        elif kind == "deleted":
            file.unlink()
        elif kind == "execute":
            file.chmod(0o755)
        elif kind == "symlink":
            file.rename(other)
            file.symlink_to(other)
        elif kind == "parent":
            file.parent.rename(other)
            file.parent.symlink_to(other)
        elif kind == "hardlink":
            os.link(file, other)
        elif kind == "fifo":
            file.unlink()
            os.mkfifo(file)
        elif kind == "alias":
            file.rename(file.with_name("PROJECT.toml"))
        elif kind == "wrong_root":
            monkeypatch.setenv("GIT_WORK_TREE", str(checkout.home))
            monkeypatch.setenv("GIT_DIR", str(checkout.root / ".git"))
        elif kind == "index_redirect":
            monkeypatch.setenv("GIT_INDEX_FILE", str(other))
        else:
            oid = checkout.git("rev-parse", "HEAD:" + MARKER)
            checkout.call(
                ["git", "update-index", "--index-info"],
                data=(
                    f"0 {'0' * len(oid)}\t{MARKER}\n100644 {oid} 2\t{MARKER}\n"
                ).encode(),
            )
    with pytest.raises(HarnessError):
        open_project(approve=True)


def test_same_project_different_consent(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(checkout)
    first = enroll()
    nested = checkout.root / "sub"
    nested.mkdir()
    monkeypatch.chdir(nested)
    (nested / "new").write_text("unrelated")
    assert open_project().worktree_id == first.worktree_id
    sibling = Repo(nested)
    monkeypatch.chdir(sibling.root)
    with pytest.raises(HarnessError, match="project_missing"):
        open_project()
    configure(sibling)
    with pytest.raises(HarnessError, match="project_unapproved"):
        open_project()
    second = enroll()
    assert second.store.root == first.store.root
    assert second.common_id != first.common_id
    assert second.worktree_id != first.worktree_id
    assert main(["project", "off", "checks"]) == 0
    monkeypatch.chdir(checkout.root)
    assert open_project().generation == first.generation
    monkeypatch.setenv("HOME", str(sibling.home))
    with pytest.raises(HarnessError, match="project_unapproved"):
        open_project()


def test_linked_directory_and_copied_pointer(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(checkout)
    primary = enroll()
    # Synthetic linked metadata in an independent fixture, read by Git itself.
    common = checkout.root / ".git"
    part = common / "worktrees" / "other"
    part.mkdir(parents=True)
    sibling = checkout.home / "linked"
    sibling.mkdir()
    pointer = f"gitdir: {part}\n"
    (sibling / ".git").write_text(pointer)
    (part / "gitdir").write_text(str(sibling / ".git") + "\n")
    (part / "commondir").write_text("../..\n")
    (part / "HEAD").write_text(checkout.git("rev-parse", "HEAD") + "\n")
    checkout.git("-C", str(sibling), "read-tree", "HEAD")
    (sibling / MARKER).parent.mkdir()
    (sibling / MARKER).write_text(CONFIG)
    monkeypatch.chdir(sibling)
    linked = open_project()
    assert linked.generation == primary.generation
    assert linked.common_id == primary.common_id
    assert linked.worktree_id != primary.worktree_id
    copied = checkout.home / "copied"
    copied.mkdir()
    (copied / ".git").write_text(pointer)
    (copied / MARKER).parent.mkdir()
    (copied / MARKER).write_text(CONFIG)
    monkeypatch.chdir(copied)
    with pytest.raises(HarnessError):
        open_project()


def test_move_and_conflicting_ids(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(checkout)
    old = enroll()
    configure(checkout, CONFIG.replace(PROJECT, "b" * 64))
    with pytest.raises(HarnessError, match="project_conflict"):
        open_project()
    with pytest.raises(HarnessError, match="project_conflict"):
        open_project(approve=True)
    configure(checkout)
    checkout.root = checkout.root.rename(checkout.root.with_name("moved"))
    monkeypatch.chdir(checkout.root)
    with pytest.raises(HarnessError, match="project_unapproved"):
        open_project()
    assert enroll().common_id != old.common_id


def test_private_list_policy(checkout: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    configure(checkout)
    proposed = open_project(approve=True)
    assert proposed.builtin_only
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    assert not proposed.confirm_privacy()
    with pytest.raises(HarnessError):
        with proposed.enroll():
            pytest.fail("Skipped the privacy decision")
    monkeypatch.setattr("builtins.input", accept)
    source = checkout.names("")
    assert not enroll().builtin_only
    source.unlink()
    with pytest.raises(HarnessError, match="leak_denylist_missing"):
        open_project()
    source.symlink_to("gone")
    with pytest.raises(HarnessError):
        open_project(approve=True)


@pytest.mark.parametrize("change", ["marker", "privacy", "renew", "off", "off_and_on"])
def test_stale_writes(checkout: Repo, change: str) -> None:
    marker = configure(checkout)
    current = enroll()
    if change == "marker":
        marker.write_text(CONFIG + "# edited\n")
    elif change == "privacy":
        checkout.names("different")
    elif change == "renew":
        enroll()
    else:
        main(["project", "off"])
        if change == "off_and_on":
            enroll()
    with pytest.raises(HarnessError):
        with current.writing():
            pytest.fail("Stale consent reached the write")


def test_two_approvals_and_aborted_append(checkout: Repo) -> None:
    configure(checkout)
    a, b = open_project(approve=True), open_project(approve=True)
    assert a.confirm_privacy() and b.confirm_privacy()
    with pytest.raises(RuntimeError):
        with a.enroll():
            raise RuntimeError
    with pytest.raises(HarnessError, match="project_unapproved"):
        open_project()
    with b.enroll():
        pass
    with pytest.raises(HarnessError):
        with a.enroll():
            pytest.fail("Lost a comparison against absent enrollment")
    assert open_project().generation == b.generation


def test_open_and_off_never_read_history(checkout: Repo) -> None:
    configure(checkout)
    with patch.object(sqlite3, "connect", side_effect=AssertionError):
        p = enroll()
        with p.writing():
            assert p.argv == ("python", "-m", "pytest", "-q")
        assert main(["project", "off"]) == 0
    assert not p.store.root.exists()


def test_policy_is_required_after_enrollment(checkout: Repo) -> None:
    configure(checkout)
    path = checkout.names()
    enroll()
    path.unlink()
    with pytest.raises(HarnessError, match="leak_denylist_missing"):
        open_project(approve=True)
    assert main(["project", "off"]) == 0


def test_unknown_local_schema_is_never_reinitialized(checkout: Repo) -> None:
    configure(checkout)
    current = enroll()
    saved = current.paths.project_enrollment(current.common_id)
    future = saved.read_bytes().replace(b"enrollment/1", b"enrollment/2")
    saved.write_bytes(future)
    for approve in (True, False):
        with pytest.raises(HarnessError):
            open_project(approve=approve)
    assert main(["project", "off"]) != 0
    assert saved.read_bytes() == future


def test_save_failure_never_enables_a_new_generation(checkout: Repo) -> None:
    configure(checkout)
    prior = enroll()
    candidate = open_project(approve=True)
    assert candidate.confirm_privacy()
    with patch(
        "harness_core.files.atomic_write", side_effect=HarnessError("file_no_space")
    ):
        with pytest.raises(HarnessError, match="file_no_space"):
            with candidate.enroll():
                pass
    assert open_project().generation == prior.generation


def test_overlapping_approvals(checkout: Repo) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    configure(checkout)
    barrier = Barrier(2)
    proposals = (open_project(approve=True), open_project(approve=True))

    def apply(current: OpenProject) -> str:
        assert current.confirm_privacy()
        barrier.wait(timeout=10)
        try:
            with current.enroll():
                pass
            return current.generation
        except HarnessError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as workers:
        answers = list(workers.map(apply, proposals))
    assert sorted(answers) == sorted(["project_changed", open_project().generation])


def test_raw_data_uses_the_repository_hash_format(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = checkout.root.parent / "wide"
    checkout.git("init", "-q", "--object-format=sha256", str(other))
    checkout.root = other
    checkout.git("config", "user.name", "Example")
    checkout.git("config", "user.email", "example" + "@example.com")
    monkeypatch.chdir(other)
    marker = configure(checkout)
    assert len(checkout.git("rev-parse", "HEAD")) == 64
    current = enroll()
    marker.write_text(CONFIG + "\n")
    with pytest.raises(HarnessError):
        with current.writing():
            pytest.fail("Changed bytes")


def test_reading_does_not_change_consent(checkout: Repo) -> None:
    marker = configure(checkout)
    current = enroll()
    os.utime(marker, ns=(1, marker.stat().st_mtime_ns))
    opened = open_project()
    with opened.writing():
        assert opened.generation == current.generation


def test_replacement_during_approval(checkout: Repo) -> None:
    marker = configure(checkout)
    candidate = open_project(approve=True)
    assert candidate.confirm_privacy()
    with pytest.raises(HarnessError, match="project_changed"):
        with candidate.enroll():
            new = marker.with_suffix(".new")
            new.write_bytes(marker.read_bytes())
            new.replace(marker)
    with pytest.raises(HarnessError, match="project_unapproved"):
        open_project()


@pytest.mark.parametrize(
    "variable",
    [
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
    ],
)
def test_git_environment_explains_the_refusal(
    checkout: Repo,
    variable: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure(checkout)
    monkeypatch.setenv(variable, "private-selection")
    assert main(["project", "propose"]) == 1
    assert capsys.readouterr().err.strip() == (
        "Git variables that select another checkout are set here. Run the command from an ordinary shell."
    )
    with pytest.raises(HarnessError, match="project_git_environment"):
        open_project()


def test_case_insensitive_checkout_spelling(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(checkout)
    original = enroll()
    alias = checkout.root.with_name(checkout.root.name.swapcase())
    if not alias.exists():
        pytest.skip("This filesystem distinguishes differently cased directory names.")
    assert alias.samefile(checkout.root)
    monkeypatch.chdir(alias)
    current = open_project()
    assert current.generation == original.generation
    assert current.worktree_id == original.worktree_id
    with current.writing():
        pass


@pytest.mark.parametrize("conversion", ["autocrlf", "attribute"])
def test_clean_checkout_line_endings(checkout: Repo, conversion: str) -> None:
    if conversion == "autocrlf":
        checkout.git("config", "core.autocrlf", "true")
    else:
        checkout.add(".gitattributes", MARKER + " text eol=crlf\n")
    marker = configure(checkout)
    approved = enroll()
    marker.unlink()
    checkout.git("checkout-index", "-u", "--", MARKER)
    assert marker.read_bytes() == CONFIG.replace("\n", "\r\n").encode()
    assert not checkout.git("status", "--porcelain")
    assert open_project().descriptor_digest == approved.descriptor_digest
    marker.write_bytes(marker.read_bytes() + b"# edited\r\n")
    with pytest.raises(HarnessError, match="project_uncommitted"):
        open_project()


def test_line_endings_without_policy_or_with_a_filter(checkout: Repo) -> None:
    marker = configure(checkout)
    marker.write_bytes(CONFIG.replace("\n", "\r\n").encode())
    with pytest.raises(HarnessError, match="project_line_endings"):
        open_project(approve=True)
    checkout.add(".gitattributes", MARKER + " text eol=crlf filter=example\n")
    checkout.commit()
    checkout.git("config", "filter.example.smudge", "touch ran; cat")
    with pytest.raises(HarnessError, match="project_line_endings"):
        open_project(approve=True)
    assert not (checkout.root / "ran").exists()


def test_committed_recipe_change_needs_new_consent(checkout: Repo) -> None:
    configure(checkout)
    initial = enroll()
    configure(checkout, CONFIG.replace('"python -m pytest -q"', ""))
    with pytest.raises(HarnessError, match="project_recipe_changed"):
        open_project()
    assert enroll().generation != initial.generation


@pytest.mark.parametrize("subject", ["enrollment", "external", "folder"])
def test_rejects_nonprivate_project_data(checkout: Repo, subject: str) -> None:
    checkout.add("readme", "example")
    checkout.commit()
    source = checkout.home / "approved.toml"
    source.write_text(CONFIG)
    assert main(["project", "propose", "--external", str(source)]) == 0
    project = enroll()
    record = project.paths.project_enrollment(project.common_id)
    target = {
        "enrollment": record,
        "external": project.paths.project_descriptor(project.common_id),
        "folder": record.parent,
    }[subject]
    target.chmod(0o755 if subject == "folder" else 0o644)
    with pytest.raises(HarnessError, match="project_invalid"):
        open_project()


@pytest.mark.parametrize("count", [1, 1000])
def test_checkout_crlf_uses_one_pinned_attribute_batch(
    checkout: Repo, count: int
) -> None:
    from harness_core import project
    from harness_core.leak.repository import Repository

    checkout.add(
        ".gitattributes",
        "*.txt text eol=crlf\n*.data -text\n*.src text eol=lf\n*.md filter=sample\n",
    )
    checkout.commit()
    head = checkout.git("rev-parse", "HEAD")
    (checkout.root / ".gitattributes").write_text("* -text\n")
    checkout.git("config", "core.autocrlf", "true")
    repo = Repository.current()
    targets = tuple(f"case {i}.txt" for i in range(count))
    others = ("x.data", "x.src", "x.md")
    with patch.object(project, "local_git", wraps=project.local_git) as run:
        assert project.checkout_crlf(repo, head, ()) == frozenset()
        assert not run.called
        assert project.checkout_crlf(repo, head, targets + others) == frozenset(targets)
        assert run.call_count == 2
