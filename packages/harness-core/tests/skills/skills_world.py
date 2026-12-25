"""The read-only inventory: every kind of placement, no write, and a fixed amount of work per home."""

import hashlib
import json
import os
import shutil
import stat
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from harness_core import skills
from harness_core.skills import bundle, ownership, placements

needs_copy = pytest.mark.skipif(
    sys.platform == "darwin",
    reason="Managed copies require Linux directory identity handles, unavailable on macOS.",
)

REVISION = "a" * 40
_active: list[list[str]] = []


@contextmanager
def watched() -> Generator[list[str]]:
    """Collect every write, rename and child process the interpreter attempts inside the block."""
    seen: list[str] = []
    _active.append(seen)
    try:
        yield seen
    finally:
        _active.pop()


def writable(root: Path) -> Path:
    """A published bundle cannot be written in. This gives the permission back, for a test that damages one."""
    for path in (root, *root.rglob("*")):
        if not path.is_symlink():
            path.chmod(path.stat().st_mode | stat.S_IWUSR)
    return root


def copied(source: Path, target: Path) -> Path:
    """A copy of a bundle's skills that its owner can edit."""
    shutil.copytree(source, target)
    return writable(target)


def seal(root: Path) -> str:
    data = skills.build_manifest(root, harness_version="1.0.0")
    (root / "skills/manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def as_checkout(root: Path) -> Path:
    (root / ".git").mkdir()
    (root / "packages/harness-core").mkdir(parents=True)
    return root


class World:
    """One bundle, one checkout with the same skills, and homes filled the way real ones are."""

    def __init__(self, release: Path, tmp_path: Path) -> None:
        self.base = tmp_path
        shutil.copytree(release / "skills/example", release / "skills/second")
        self.pin = seal(release)
        self.store = bundle.Store(
            tmp_path / "data/skill-releases", tmp_path / "data/skill-revisions"
        )
        bundle.emit(release, self.store, revision=REVISION, pin=self.pin)
        self.root = self.store.root(self.pin)
        self.reference = bundle.candidate(self.root, self.pin)
        self.state = tmp_path / "state"
        self.checkout = tmp_path / "checkout"
        shutil.copytree(release / "skills", self.checkout / "skills")
        as_checkout(self.checkout)
        self.checkout_pin = self.pin

    def home(self, name: str, mode: str = "link") -> skills.Home:
        return skills.Home(name, self.base / "homes" / name, mode)  # type: ignore[arg-type]

    def from_checkout(self, home: skills.Home) -> None:
        self.checkout_pin = seal(self.checkout)
        placed = skills.check(
            self.checkout,
            [home],
            pin=self.checkout_pin,
            state_dir=self.state,
            checkout=True,
            repair=True,
        )
        assert placed.ok, placed.to_dict()

    def dest(self, home: skills.Home, name: str) -> ownership.Destination:
        path = home.skills_dir.resolve() / name
        return ownership.Destination(path, self.state, path, None, home.mode)

    def list(
        self, *homes: skills.Home, reference: bundle.Reference | None = None
    ) -> placements.Inventory:
        return placements.inventory(
            homes,
            state_dir=self.state,
            store=self.store,
            reference=reference or self.reference,
        )


@pytest.fixture
def world(release: Path, tmp_path: Path) -> World:
    return World(release, tmp_path)


# --- where a link leads is the system's answer; the folder compared is proved by handles ------------------------


def record(
    world: World, home: skills.Home, name: str, *, old: str | None = None
) -> None:
    """The record the harness would hold for the link that is in the home now."""
    dest = world.dest(home, name)
    placed = ownership.identify(dest.path)
    assert placed is not None
    world.state.mkdir(mode=0o700, exist_ok=True)
    dest.private.mkdir(mode=0o700, exist_ok=True)
    pending = None
    if old is not None:
        pending = ownership.Pending(
            replace(placed, target=old), "stage", False, world.pin
        )
    dest.receipt.write_text(
        json.dumps(
            ownership.Receipt(
                dest.key, name, placed, world.pin, 1, pending, True
            ).document()
        )
    )
    dest.receipt.chmod(0o600)


def link(
    world: World, home: skills.Home, name: str, text: str | Path, *, known: bool = True
) -> Path:
    """A link with this text in a home, recorded as the harness records one unless ``known`` is false."""
    home.skills_dir.mkdir(parents=True, exist_ok=True)
    made = home.skills_dir / name
    if os.path.lexists(made):
        made.unlink()
    made.symlink_to(text)
    if known:
        record(world, home, name)
    return made
