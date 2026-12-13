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
from .test_rules import home as home
from .test_rules import snapshot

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


@pytest.mark.parametrize("relative", [False, True])
def test_linked_directory_and_copied_pointer(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch, relative: bool
) -> None:
    configure(checkout)
    primary = enroll()
    # Synthetic linked metadata in an independent fixture, read by Git itself.
    common = checkout.root / ".git"
    part = common / "worktrees" / "other"
    part.mkdir(parents=True)
    sibling = checkout.home / "linked"
    sibling.mkdir()
    pointer = f"gitdir: {os.path.relpath(part, sibling) if relative else part}\n"
    (sibling / ".git").write_text(pointer)
    backlink = sibling / ".git"
    (part / "gitdir").write_text(
        (os.path.relpath(backlink, part) if relative else str(backlink)) + "\n"
    )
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


def test_absorbed_submodule_is_its_own_project(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(checkout)
    parent = enroll()
    child = checkout.root / "component"
    checkout.git("init", "-q", str(child))
    marker = child / MARKER
    marker.parent.mkdir()
    marker.write_text(CONFIG)
    checkout.git("-C", str(child), "add", "--", MARKER)
    checkout.git(
        "-C",
        str(child),
        "-c",
        "user.name=Example",
        "-c",
        "user.email=example" + "@example.com",
        "commit",
        "-qm",
        "inside",
    )
    checkout.add(
        ".gitmodules", '[submodule "component"]\npath = component\nurl = ../component\n'
    )
    checkout.git("add", "--", "component")
    checkout.commit()
    checkout.git("submodule", "absorbgitdirs", "--", "component")
    assert (child / ".git").is_file()
    assert checkout.git(
        "-C", str(child), "rev-parse", "--show-superproject-working-tree"
    ) == str(checkout.root)
    monkeypatch.chdir(child)
    assert main(["project", "propose"]) == 0
    with pytest.raises(HarnessError, match="project_unapproved"):
        open_project()
    own = enroll()
    assert own.common_id != parent.common_id
    assert own.worktree_id != parent.worktree_id
    assert own.store.root == parent.store.root
    sibling = child.with_name("copied")
    sibling.mkdir()
    (sibling / ".git").write_bytes((child / ".git").read_bytes())
    monkeypatch.chdir(sibling)
    with pytest.raises(HarnessError):
        open_project(approve=True)


def test_separate_git_dir_is_not_a_submodule(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    place = checkout.home / "checkout"
    checkout.git(
        "init", "-q", "--separate-git-dir", str(checkout.home / "objects"), str(place)
    )
    monkeypatch.chdir(place)
    with pytest.raises(HarnessError, match="project_conflict"):
        open_project()


@pytest.mark.parametrize("kind", ["default", "xdg", "ancestor"])
def test_config_aliases_share_the_existing_private_record(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    configure(checkout)
    real = checkout.home / "physical"
    real.mkdir()
    if kind == "ancestor":
        real = real / "nested"
        real.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(real))
    (real / "agent-harness").mkdir(mode=0o700)
    original_list = real / "agent-harness" / "leak-denylist.txt"
    original_list.write_text("unrelatedterm\n")
    current = enroll()
    alias = checkout.home / ".config"
    alias.symlink_to(real.parent if kind == "ancestor" else real)
    if kind == "default":
        monkeypatch.delenv("XDG_CONFIG_HOME")
    else:
        monkeypatch.setenv(
            "XDG_CONFIG_HOME", str(alias / "nested" if kind == "ancestor" else alias)
        )
    opened = open_project()
    assert opened.generation == current.generation and opened.paths == current.paths
    assert opened.denylist.literal_count == 1
    selected = (
        alias
        / ("nested" if kind == "ancestor" else ".")
        / "agent-harness"
        / original_list.name
    )
    assert main(["decision", "verify", "--denylist", str(selected)]) == 0
    assert main(["project", "off"]) == 0


def test_private_application_directory_cannot_be_a_link(checkout: Repo) -> None:
    configure(checkout)
    original = enroll()
    base = original.paths.config
    saved = base.rename(base.with_name("saved"))
    base.symlink_to(saved)
    with pytest.raises(HarnessError):
        open_project()


@pytest.mark.parametrize("selection", ["dotdot", "alias", "leaf", "retarget"])
def test_external_parent_resolution(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch, selection: str
) -> None:
    checkout.add("readme", "example")
    checkout.commit()
    root = checkout.root.parent
    actual = root / "private"
    actual.mkdir()
    inside = actual / "here"
    inside.mkdir()
    alias = root / "short"
    alias.symlink_to(inside)
    source = actual / "project.toml"
    source.write_text(CONFIG)
    linked = actual / "linked.toml"
    linked.symlink_to(source)
    parts = {
        "dotdot": "../private/project.toml",
        "alias": "../short/../project.toml",
        "leaf": "../private/linked.toml",
        "retarget": "../short/../project.toml",
    }
    if selection == "retarget":

        def retarget(prompt: str) -> str:
            alias.unlink()
            alias.symlink_to(actual)
            (root / "project.toml").write_text(CONFIG)
            return "y"

        monkeypatch.setattr("builtins.input", retarget)
    result = main(["project", "propose", "--external", parts[selection]])
    if selection in ("leaf", "retarget"):
        assert result == 1
        with pytest.raises(HarnessError, match="project_missing"):
            open_project(approve=True)
    else:
        assert result == 0
        assert enroll().project == PROJECT


@pytest.mark.parametrize("linked", [False, True])
def test_preexisting_home_keeps_its_registrations(
    home: Path,
    linked: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from harness_cli import private_list
    from harness_core import paths

    monkeypatch.setenv("PATH", str(home) + os.pathsep + os.defpath)
    fake = home / "claude"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o700)
    agent = home / ".claude"
    agent.mkdir()
    folder = home / "physical" if linked else home / ".config"
    folder.mkdir()
    if linked:
        (home / ".config").symlink_to(folder)
    config = folder / "agent-harness"
    config.mkdir(mode=0o700)
    private = config / "leak-denylist.txt"
    private.write_text("unrelatedterm\n")
    with patch("builtins.input", side_effect=AssertionError):
        assert main(["guard", "add"]) == 0
        assert main(["rules", "add"]) == 0
        assert main(["skills", "install"]) == 0
        skill = agent / "skills" / "example"
        tracked = [agent / "settings.json", agent / "CLAUDE.md", private]
        original = [snapshot(p) for p in tracked]
        target = skill.readlink()
        capsys.readouterr()
        assert main(["guard", "status"]) == 0
        assert "Guard registered" in capsys.readouterr().out
        assert main(["rules", "status"]) == 0
        assert main(["skills", "install", "--dry-run"]) == 0
        assert "already installed" in capsys.readouterr().out
        assert skill.readlink() == target
        assert private_list.read(required=True)[0].literal_count == 1
        assert paths.resolve().leak_denylist == private
        assert [snapshot(p) for p in tracked] == original


def _commit_subrepo(repo: Repo, folder: Path, text: str = CONFIG) -> None:
    repo.git("init", "-q", "-b", "main", str(folder))
    marker = folder / MARKER
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(text)
    repo.git("-C", str(folder), "add", "--", MARKER)
    repo.git(
        "-C",
        str(folder),
        "-c",
        "user.name=Example",
        "-c",
        "user.email=example" + "@example.com",
        "commit",
        "-qm",
        "init",
    )


@pytest.mark.parametrize(
    "redirect",
    ["separate", "enrolled", "symlink_entry", "symlink_modules"],
)
def test_redirected_submodule_gitdir_outside_parent_is_refused(
    checkout: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    redirect: str,
) -> None:
    configure(checkout)
    child = checkout.root / "component"
    _commit_subrepo(checkout, child)
    checkout.add(
        ".gitmodules", '[submodule "component"]\npath = component\nurl = ../component\n'
    )
    checkout.git("add", "--", "component")
    checkout.commit()
    checkout.git("submodule", "absorbgitdirs", "--", "component")
    if redirect == "enrolled":
        other_base = checkout.home / "other_checkout"
        other_base.mkdir()
        other = Repo(other_base)
        configure(other)
        monkeypatch.chdir(other.root)
        enroll()
        target_gd = other.root / ".git"
        checkout.git(
            "--git-dir",
            str(target_gd),
            "config",
            "--local",
            "core.worktree",
            str(child),
        )
        (child / MARKER).write_text(CONFIG)
        (child / ".git").write_text(f"gitdir: {target_gd}\n")
    else:
        external_gd = checkout.home / "external_gd"
        checkout.git("init", "-q", "--bare", str(external_gd))
        checkout.git(
            "--git-dir",
            str(external_gd),
            "config",
            "--local",
            "core.bare",
            "false",
        )
        checkout.git(
            "--git-dir",
            str(external_gd),
            "config",
            "--local",
            "core.worktree",
            str(child),
        )
        checkout.git("--git-dir", str(external_gd), "add", "--", MARKER)
        checkout.git(
            "--git-dir",
            str(external_gd),
            "-c",
            "user.name=Example",
            "-c",
            "user.email=example" + "@example.com",
            "commit",
            "-qm",
            "external",
        )
        if redirect == "separate":
            (child / ".git").write_text(f"gitdir: {external_gd}\n")
        elif redirect == "symlink_entry":
            alias = checkout.root / ".git" / "modules" / "alias"
            alias.symlink_to(external_gd)
            (child / ".git").write_text(f"gitdir: {alias}\n")
        else:
            modules = checkout.root / ".git" / "modules"
            moved = checkout.home / "moved_modules"
            modules.rename(moved)
            (moved / "component").rename(checkout.home / "old_component")
            (moved / "component").symlink_to(external_gd)
            modules.symlink_to(moved)
    monkeypatch.chdir(child)
    capsys.readouterr()
    with pytest.raises(HarnessError, match="project_conflict"):
        open_project()
    with pytest.raises(HarnessError, match="project_conflict"):
        open_project(approve=True)
    assert main(["project", "propose"]) == 1
    assert "Project settings conflict." in capsys.readouterr().err


def test_valid_submodule_layouts_resolve_independently(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(checkout)
    parent = enroll()
    sources = checkout.home / "sources"
    sources.mkdir()
    inner_src = sources / "inner"
    _commit_subrepo(checkout, inner_src)
    outer_src = sources / "outer"
    _commit_subrepo(checkout, outer_src)
    checkout.git(
        "-C",
        str(outer_src),
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(inner_src),
        "inner",
    )
    checkout.git(
        "-C",
        str(outer_src),
        "-c",
        "user.name=Example",
        "-c",
        "user.email=example" + "@example.com",
        "commit",
        "-qm",
        "add inner",
    )
    checkout.git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(outer_src),
        "outer",
    )
    checkout.git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "-q",
        "--init",
        "--recursive",
    )
    checkout.commit()

    wt = checkout.home / "parent_wt"
    checkout.git("worktree", "add", "-q", "-b", "wt-sub", str(wt))
    checkout.git(
        "-C",
        str(wt),
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "-q",
        "--init",
        "--recursive",
    )
    wt_rel = checkout.home / "parent_wt_rel"
    checkout.git(
        "-c",
        "worktree.useRelativePaths=true",
        "worktree",
        "add",
        "-q",
        "-b",
        "wt-sub-rel",
        str(wt_rel),
    )
    checkout.git(
        "-C",
        str(wt_rel),
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "-q",
        "--init",
        "--recursive",
    )

    seen_common = {parent.common_id}
    for sub in (
        checkout.root / "outer",
        checkout.root / "outer" / "inner",
        wt / "outer",
        wt / "outer" / "inner",
        wt_rel / "outer",
    ):
        assert (sub / ".git").is_file()
        monkeypatch.chdir(sub)
        assert main(["project", "propose"]) == 0
        own = enroll()
        assert own.common_id not in seen_common
        seen_common.add(own.common_id)
        sub_dir = sub / "nested_dir"
        sub_dir.mkdir()
        monkeypatch.chdir(sub_dir)
        assert open_project().worktree_id == own.worktree_id


def test_linked_private_list_works_across_commands(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from harness_core import paths

    outside = checkout.home / "shared-list.txt"
    outside.write_text("canaryterm\n")
    outside.chmod(0o644)
    locations = paths.resolve()
    locations.config.mkdir(parents=True, mode=0o700)
    link = locations.leak_denylist
    link.symlink_to(outside)

    checkout.add("test_demo.py", "def test_one():\n    assert True\n")
    checkout.commit()
    assert main(["project", "propose", "--suite", "pytest"]) == 0
    marker = checkout.root / MARKER
    original = marker.read_text()
    marker.write_text(original + "# canaryterm\n")
    capsys.readouterr()
    assert main(["project", "propose"]) == 1
    assert "Private data detected. Nothing published." in capsys.readouterr().err
    marker.write_text(original)
    checkout.git("add", "--", MARKER)
    checkout.commit()

    assert main(["check", "approve"]) == 0
    opened = open_project()
    assert not opened.builtin_only
    assert opened.denylist.literal_count == 1
    capsys.readouterr()
    assert main(["check"]) == 0
    assert "1 of 1 passed. Exit 0." in capsys.readouterr().out
    capsys.readouterr()
    for extra in ([], ["--denylist", str(link)]):
        assert main(["decision", "verify", *extra]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["examined"] >= 2 and report["problems"] == []
    fifo = checkout.home / "not-regular"
    os.mkfifo(fifo)
    link.unlink()
    link.symlink_to(fifo)
    with pytest.raises(HarnessError, match="project_invalid"):
        open_project()


@pytest.mark.parametrize("same_content", [False, True])
@pytest.mark.parametrize("operation", ["propose", "approve"])
def test_linked_private_list_retarget_during_prompt_is_refused(
    checkout: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    same_content: bool,
    operation: str,
) -> None:
    from harness_core import paths

    first = checkout.home / "list-a.txt"
    second = checkout.home / "list-b.txt"
    first.write_text("sampleterm\n")
    second.write_text("sampleterm\n" if same_content else "differentterm\n")
    locations = paths.resolve()
    locations.config.mkdir(parents=True, mode=0o700)
    link = locations.leak_denylist
    link.symlink_to(first)

    def retarget() -> None:
        link.unlink()
        link.symlink_to(second)

    if operation == "propose":
        checkout.add("pyproject.toml", "[tool.pytest.ini_options]\n")
        checkout.commit()

        def answer(prompt: str) -> str:
            retarget()
            return "y"

        monkeypatch.setattr("builtins.input", answer)
        capsys.readouterr()
        assert main(["project", "propose", "--suite", "pytest"]) == 1
        assert "Project settings or local consent changed." in capsys.readouterr().err
        assert not (checkout.root / MARKER).exists()
    else:
        configure(checkout)
        candidate = open_project(approve=True)
        assert candidate.confirm_privacy()
        retarget()
        with pytest.raises(HarnessError, match="project_changed"):
            with candidate.enroll():
                pass
        with pytest.raises(HarnessError, match="project_unapproved"):
            open_project()


@pytest.mark.parametrize(
    "subject",
    [
        "application",
        "projects",
        "project_dir",
        "enrollment",
        "external",
        "lock",
        "turnstile",
    ],
)
def test_no_other_path_below_application_folder_may_be_a_link(
    checkout: Repo, subject: str
) -> None:
    from harness_core import paths

    outside_list = checkout.home / "private-names.txt"
    outside_list.write_text("sampleterm\n")
    locations = paths.resolve()
    locations.config.mkdir(parents=True, mode=0o700)
    locations.leak_denylist.symlink_to(outside_list)

    checkout.add("readme", "example")
    checkout.commit()
    source = checkout.home / "approved.toml"
    source.write_text(CONFIG)
    assert main(["project", "propose", "--external", str(source)]) == 0
    current = enroll()

    pdir = current.paths.project_config_dir(current.common_id)
    lock_path = current.paths.project_lock(current.common_id)
    turn_path = lock_path.with_name(lock_path.name + ".turn")
    target = {
        "application": current.paths.config,
        "projects": current.paths.projects_config_dir,
        "project_dir": pdir,
        "enrollment": current.paths.project_enrollment(current.common_id),
        "external": current.paths.project_descriptor(current.common_id),
        "lock": lock_path,
        "turnstile": turn_path,
    }[subject]
    moved = checkout.home / f"moved-{subject}"
    if target.exists():
        target.rename(moved)
    else:
        moved.write_bytes(b"")
        moved.chmod(0o600)
    target.symlink_to(moved)

    if subject in ("lock", "turnstile"):
        with pytest.raises(HarnessError):
            with current.writing():
                pass
        assert main(["project", "off"]) == 1
    else:
        with pytest.raises(HarnessError):
            open_project()


@pytest.mark.parametrize("mode", ["absolute", "relative_same_depth", "relative_nested"])
def test_moved_linked_worktree_reports_conflict(
    checkout: Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    configure(checkout)
    enroll()
    wt = checkout.home / "linked_wt"
    if mode == "absolute":
        checkout.git("worktree", "add", "-q", "-b", "wt-abs", str(wt))
    else:
        checkout.git(
            "-c",
            "worktree.useRelativePaths=true",
            "worktree",
            "add",
            "-q",
            "-b",
            f"wt-{mode}",
            str(wt),
        )
    if mode == "relative_nested":
        parent = checkout.home / "deeper"
        parent.mkdir()
        moved = parent / "moved_wt"
    else:
        moved = checkout.home / "moved_wt"
    wt.rename(moved)
    monkeypatch.chdir(moved)
    capsys.readouterr()
    with pytest.raises(HarnessError, match="project_conflict"):
        open_project()
    assert main(["project", "propose"]) == 1
    assert "Project settings conflict." in capsys.readouterr().err
    assert main(["project", "off"]) == 1
    assert "Project settings conflict." in capsys.readouterr().err
