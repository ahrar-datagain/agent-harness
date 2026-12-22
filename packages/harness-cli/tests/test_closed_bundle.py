"""A published bundle cannot be written in by mistake: every agent that links to it reads the same files."""

import json
import os
import shutil
import stat
from pathlib import Path

import pytest

from harness_cli import skills as authoring
from harness_core import paths
from harness_core.skills import bundle

from . import test_release_placements as shared
from .test_onboarding import agent
from .test_release_placements import (
    REV_A,
    REV_B,
    doctor,
    folders,
    from_checkout,
    needs_copy,
    release,
    row,
    run,
    state_folders,
    store_root,
    surface,
)

home = shared.home

pytestmark = pytest.mark.skipif(
    os.geteuid() == 0, reason="Permissions do not bind the root user."
)
RELEASE = "Text of the installed release."


def reopened(pin: str) -> Path:
    """A bundle as every build before this one published it: its owner can write in it."""
    root = store_root(pin)
    for at, _, files in os.walk(root):
        Path(at).chmod(0o755)
        for name in files:
            (Path(at) / name).chmod(0o644)
    return root


def open_places(root: Path) -> list[Path]:
    return [
        path
        for path in (root, *root.rglob("*"))
        if stat.S_IMODE(path.lstat().st_mode) & 0o222
    ]


@pytest.mark.parametrize("through", ["claude", "codex"])
def test_a_save_through_an_agents_link_changes_no_other_agents_skill(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], through: str
) -> None:
    agent(home, "claude")
    agent(home, "codex")
    pin = release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    link = folders(home)[through] / "second"
    before = surface(store_root(pin))

    draft = home / "draft.md"
    draft.write_text("edit")
    attempts = {
        "save": lambda: (link / "SKILL.md").write_text("edit"),
        "new file": lambda: (link / "notes.txt").write_text("edit"),
        "compiled script": lambda: (link / "__pycache__").mkdir(),
        # What an editor does: a new file beside it, then a rename over it.
        "replace": lambda: os.replace(draft, link / "SKILL.md"),
        "delete": lambda: (link / "SKILL.md").unlink(),
        "delete all": lambda: shutil.rmtree(link.resolve()),
        "new skill": lambda: (link.resolve().parent / "third").mkdir(),
        "rename": lambda: link.resolve().rename(link.resolve().parent / "other"),
    }
    for what, attempt in attempts.items():
        with pytest.raises(PermissionError):
            attempt()
        assert surface(store_root(pin)) == before, what
    for name in ("claude", "codex"):
        assert RELEASE in (folders(home)[name] / "second/SKILL.md").read_text()
    assert bundle.source(paths.resolve())[0].state == "ok"
    assert run(capsys, "skills", "install")[0] == 0


@needs_copy
def test_a_copied_skill_stays_its_owners_to_change(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "agy")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    copy = folders(home)["antigravity"] / "second"
    with (copy / "SKILL.md").open("a") as text:
        text.write("mine\n")
    (copy / "notes.txt").write_text("mine")
    # And the harness can still replace such a folder.
    release(tmp_path, REV_B, "Text of the next release.")
    assert doctor(capsys, "doctor", "--fix")[0] in (0, 3)
    assert "Text of the next release." in (copy / "SKILL.md").read_text()


READS = [
    ["doctor"],
    ["doctor", "--json"],
    ["skills", "inventory"],
    ["skills", "install", "--dry-run"],
    ["skills", "move", "--accept-links", "--all", "--dry-run"],
]


@pytest.mark.parametrize(
    "writer",
    [
        ["skills", "install"],
        ["onboard"],
        ["doctor", "--fix"],
        ["skills", "move", "--accept-links", "--all"],
    ],
)
def test_a_bundle_that_was_published_open_is_closed_by_the_first_run_that_writes(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], writer: list[str]
) -> None:
    agent(home, "claude")
    if "move" in writer:
        from_checkout(capsys)
    pin = release(tmp_path, REV_A)
    root = reopened(pin)
    before = surface(root)
    everything = len(open_places(root))
    for argv in READS:
        _, out, _ = run(capsys, *argv)
        assert authoring.SHUT not in out
        assert len(open_places(root)) == everything

    code, out, _ = run(capsys, *writer)
    assert code in (0, 3) and out.count(authoring.SHUT) == 1, out
    assert open_places(root) == [] and surface(root) == before
    assert RELEASE in (folders(home)["claude"] / "second/SKILL.md").read_text()
    # Said once: there is nothing more to do.
    (folders(home)["claude"] / "example").unlink()
    _, out, _ = run(capsys, "skills", "install")
    assert authoring.SHUT not in out


def test_the_bundle_command_closes_one_it_finds_and_deleting_one_takes_the_said_step(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pin = release(tmp_path, REV_A)
    root = reopened(pin)
    argv = ["skills", "bundle", "--release-root", str(tmp_path / f"export-{REV_A[:4]}")]
    argv += ["--revision", REV_A, "--pin", pin]
    code, out, _ = run(capsys, *argv)
    assert code == 0 and "Took the write permission from that bundle." in out
    assert open_places(root) == []
    code, out, _ = run(capsys, *argv, "--json")
    assert code == 0 and json.loads(out)["closed"] is False
    # As the page says it: the permission first, then the folder.
    for path in (root, *root.rglob("*")):
        path.chmod(path.stat().st_mode | stat.S_IWUSR)
    shutil.rmtree(root)
    assert run(capsys, *argv)[0] == 0 and open_places(root) == []


@pytest.mark.parametrize(
    "writer",
    [
        ["skills", "install"],
        ["doctor", "--fix"],
        ["skills", "move", "--accept-links", "--all"],
    ],
)
def test_nothing_is_linked_to_a_bundle_that_stays_open(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    writer: list[str],
) -> None:
    agent(home, "claude")
    if "move" in writer:
        from_checkout(capsys)
    pin = release(tmp_path, REV_A)
    reopened(pin)
    agent(home, "codex")
    before = surface(home / ".claude", home / ".agents", *state_folders()[:1])

    def ignored(fd: int, mode: int) -> None:
        """A volume that takes the call and keeps the permissions."""

    with monkeypatch.context() as patch:
        patch.setattr(os, "fchmod", ignored)
        code, out, err = run(capsys, *writer)
    assert code == 1
    assert "The write permission could not be taken" in out + err
    assert surface(home / ".claude", home / ".agents", *state_folders()[:1]) == before


def test_a_move_can_be_taken_back_whatever_became_of_the_bundle(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An undo links to nothing in the bundle, so it asks nothing of it."""
    agent(home, "claude")
    from_checkout(capsys)
    pin = release(tmp_path, REV_A)
    assert run(capsys, "skills", "move", "--accept-links", "--all")[0] == 0
    root = reopened(pin)

    def refused(_: Path) -> bool:
        raise AssertionError("nobody asked for this")

    with monkeypatch.context() as patch:
        patch.setattr(bundle, "close", refused)
        code, out, _ = run(capsys, "skills", "move", "--undo", "--all")
    assert code == 0 and authoring.SHUT not in out and open_places(root)
    _, rows = doctor(capsys)
    assert "It links into a checkout" in row(rows, "Claude Code / second")["message"]
