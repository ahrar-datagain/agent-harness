"""The read-only inventory: every kind of placement, no write, and a fixed amount of work per home."""

import hashlib
import json
import os
import shutil
import stat
import sys
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest import mock

import pytest

from harness_core import files, skills
from harness_core.errors import HarnessError
from harness_core.skills import bundle, ownership, placements, tree
from harness_core.skills.snapshot import Visit

needs_copy = pytest.mark.skipif(
    sys.platform == "darwin",
    reason="Managed copies require Linux directory identity handles, unavailable on macOS.",
)

REVISION = "a" * 40
_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_FORBIDDEN = {
    "os.mkdir",
    "os.rmdir",
    "os.remove",
    "os.rename",
    "os.symlink",
    "os.link",
    "os.chmod",
    "os.chown",
    "os.truncate",
    "os.utime",
    "os.mkfifo",
    "os.mknod",
    "shutil.rmtree",
    "shutil.copyfile",
    "shutil.move",
    "tempfile.mkstemp",
    "tempfile.mkdtemp",
}
_SPAWNS = {
    "subprocess.Popen",
    "os.system",
    "os.exec",
    "os.fork",
    "os.forkpty",
    "os.posix_spawn",
    "os.spawn",
}
_active: list[list[str]] = []


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not _active:
        return
    seen = _active[-1]
    if event == "open" and isinstance(args[2], int) and args[2] & _WRITES:
        seen.append("open-for-writing")
    elif event in _FORBIDDEN or event in _SPAWNS:
        seen.append(event)
    elif event == "ctypes.dlsym" and "rename" in str(args[1]):
        seen.append("rename")


sys.addaudithook(_audit)


@contextmanager
def watched() -> Generator[list[str]]:
    """Collect every write, rename and child process the interpreter attempts inside the block."""
    seen: list[str] = []
    _active.append(seen)
    try:
        yield seen
    finally:
        _active.pop()


def seal(root: Path) -> str:
    data = skills.build_manifest(root, harness_version="1.0.0")
    (root / "skills/manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def as_checkout(root: Path) -> Path:
    (root / ".git").mkdir()
    (root / "packages/harness-core").mkdir(parents=True)
    return root


def surface(base: Path) -> dict[str, tuple[object, ...]]:
    """Everything a write would disturb. Access times are left out: reading may move them."""
    found: dict[str, tuple[object, ...]] = {}
    for path in sorted(base.rglob("*")):
        info = path.lstat()
        link = os.readlink(path) if stat.S_ISLNK(info.st_mode) else None
        found[str(path)] = (*tree.key(info), info.st_mode, link)
    return found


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

    def from_release(self, home: skills.Home) -> None:
        placed = skills.repair(
            self.root,
            [home],
            pin=self.pin,
            state_dir=self.state,
            releases_root=self.store.releases,
        )
        assert placed.ok, placed.to_dict()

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


def rows(
    result: placements.Inventory,
) -> dict[tuple[str, str], placements.Placement]:
    return {
        (result.homes[row.home].home.provider, row.skill): row
        for row in result.placements
    }


def facts(row: placements.Placement) -> tuple[str, str, str | None, str]:
    return row.kind, row.match, row.reason, row.record


def test_every_kind_of_link_and_folder_is_told_apart(world: World) -> None:
    released, linked, plain = (
        world.home("released"),
        world.home("linked"),
        world.home("plain"),
    )
    alias, broken, odd = world.home("alias"), world.home("broken"), world.home("odd")
    absent = world.home("absent")
    world.from_release(released)
    # A cache folder in a working copy is not skill content and does not make it differ.
    (world.checkout / "skills/example/__pycache__").mkdir()
    world.from_checkout(linked)

    plain.skills_dir.mkdir(parents=True)
    shutil.copytree(world.root / "skills/example", plain.skills_dir / "example")

    unrelated = world.base / "unrelated/second"
    unrelated.mkdir(parents=True)
    (unrelated / "SKILL.md").write_bytes(
        (world.root / "skills/second/SKILL.md").read_bytes()
    )
    alias.skills_dir.mkdir(parents=True)
    (alias.skills_dir / "example").symlink_to(plain.skills_dir / "example")
    (alias.skills_dir / "second").symlink_to(unrelated)

    broken.skills_dir.mkdir(parents=True)
    (broken.skills_dir / "example").symlink_to(world.base / "gone/skills/example")
    lost = world.store.releases / ("0" * 64) / "skills/second"
    (broken.skills_dir / "second").symlink_to(lost)

    odd.skills_dir.mkdir(parents=True)
    (odd.skills_dir / "example").write_text("a file, not a folder")
    (odd.skills_dir / "second").symlink_to(plain.skills_dir / "example" / "SKILL.md")

    result = world.list(released, linked, plain, alias, broken, odd, absent)
    found = rows(result)
    assert {key: facts(row) for key, row in found.items()} == {
        ("released", "example"): ("release_link", "match", None, "equal_unproven"),
        ("released", "second"): ("release_link", "match", None, "equal_unproven"),
        ("linked", "example"): ("checkout_link", "match", None, "equal_unproven"),
        ("linked", "second"): ("checkout_link", "match", None, "equal_unproven"),
        ("plain", "example"): ("directory", "match", None, "none"),
        ("plain", "second"): ("missing", "absent", None, "none"),
        ("alias", "example"): ("other_link", "match", None, "none"),
        ("alias", "second"): (
            "other_link",
            "not_compared",
            "skill_target_foreign",
            "none",
        ),
        ("broken", "example"): ("other_link", "target_missing", None, "none"),
        ("broken", "second"): ("release_link", "target_missing", None, "none"),
        ("odd", "example"): ("other", "not_compared", "skill_tree_type", "none"),
        ("odd", "second"): (
            "other_link",
            "not_compared",
            "skill_target_foreign",
            "none",
        ),
    }
    assert [
        (view.home.provider, view.state, view.placements, view.unnamed)
        for view in result.homes
    ] == [
        ("released", "ok", 2, 0),
        ("linked", "ok", 2, 0),
        ("plain", "ok", 2, 0),
        ("alias", "ok", 2, 0),
        ("broken", "ok", 2, 0),
        ("odd", "ok", 2, 0),
        ("absent", "absent", 0, 0),
    ]
    link = found["released", "example"]
    assert link.release_id == world.pin
    assert link.target == link.resolves_to == world.root / "skills/example"
    assert link.receipt is not None and link.receipt.release_id == world.pin
    assert found["linked", "example"].resolves_to == world.checkout / "skills/example"
    assert found["plain", "example"].target is None
    assert found["plain", "example"].resolves_to is None
    assert found["alias", "example"].resolves_to == plain.skills_dir / "example"
    dangling = found["broken", "second"]
    assert (dangling.target, dangling.resolves_to) == (lost, None)
    assert dangling.release_id == "0" * 64
    # Five trees of two files are read once each, though six placements reach them.
    assert result.hashed_files == 5 * 2

    document = result.to_dict(lambda path: path.name, str.upper)
    assert document["schema"] == "agent-harness/skill-inventory/1"
    assert document["summary"] == {
        "placements": 12,
        "kinds": {
            "checkout_link": 2,
            "directory": 1,
            "missing": 1,
            "other": 1,
            "other_link": 4,
            "release_link": 3,
        },
        "bundle": {
            "absent": 1,
            "match": 6,
            "not_compared": 3,
            "target_missing": 2,
        },
        "receipts": {"equal_unproven": 4, "none": 8},
    }
    first = document["placements"][0]  # type: ignore[index]
    assert first == {
        "home": 0,
        "skill": "EXAMPLE",
        "kind": "release_link",
        "target": "example",
        "resolves_to": "example",
        "release_id": world.pin,
        "bundle": "match",
        "reason": None,
        "receipt": {
            "state": "equal_unproven",
            "reason": None,
            "mode": "link",
            "checkout": False,
            "release_id": world.pin,
            "pins_reference": True,
        },
    }


def reads(
    world: World, *homes: skills.Home, reference: bundle.Reference | None = None
) -> tuple[placements.Inventory, set[Path]]:
    """One listing, and every file it read."""
    with mock.patch.object(tree, "read", wraps=tree.read) as read:
        result = world.list(*homes, reference=reference)
    return result, {Path(call.args[0]) for call in read.call_args_list}


def test_what_a_link_leads_to_is_identified_before_it_is_opened(world: World) -> None:
    """Looking like a checkout or lying in the store proves nothing: digest, record and name do."""
    home, other = world.home("mine"), world.home("other")
    home.skills_dir.mkdir(parents=True)
    other.skills_dir.mkdir(parents=True)
    text = (world.root / "skills/example/SKILL.md").read_bytes()

    def folder(path: Path) -> Path:
        path.mkdir(parents=True)
        (path / "SKILL.md").write_bytes(text)
        return path

    # A tree with everything a working copy of the harness has, which no record names.
    (world.base / "alike/skills").mkdir(parents=True)
    alike = as_checkout(world.base / "alike")
    (alike / "skills/manifest.json").write_text("not a manifest")
    cases = {
        "another name in a tree that looks like a checkout": (
            folder(alike / "skills/different"),
            "skill_target_foreign",
        ),
        "the right name in a tree that looks like a checkout": (
            folder(alike / "skills/example"),
            "skill_target_foreign",
        ),
        "a folder of the store whose name is no digest": (
            folder(world.store.releases / "personal/skills/example"),
            "skill_target_foreign",
        ),
        "a digest-named folder of the store without a manifest": (
            folder(world.store.releases / ("c" * 64) / "skills/example"),
            "skill_manifest_missing",
        ),
        "another agent's folder of another name": (
            folder(other.skills_dir / "my-notes"),
            "skill_target_foreign",
        ),
    }
    wrong = world.store.releases / ("d" * 64)
    shutil.copytree(world.root, wrong)
    cases["a digest-named folder whose manifest hashes to another digest"] = (
        wrong / "skills/example",
        "skill_manifest_pin",
    )
    link = home.skills_dir / "example"
    for what, (target, reason) in cases.items():
        link.symlink_to(target)
        result, read = reads(world, home, other)
        row = rows(result)["mine", "example"]
        assert (facts(row), row.release_id) == (
            ("other_link", "not_compared", reason, "none"),
            None,
        ), what
        assert row.target == row.resolves_to == target, what
        # Not one file below what the link leads to was read.
        assert not {path for path in read if target in path.parents}, what
        link.unlink()

    # Under a name that no release ships and no record names, such a link is counted and not named.
    for name, target in (
        ("made-up", alike / "skills/different"),
        ("made-up-two", world.store.releases / "personal/skills/example"),
        ("example", world.store.releases / ("c" * 64) / "skills/example"),
    ):
        (home.skills_dir / name).symlink_to(target)
    result, read = reads(world, home)
    assert sorted(row.skill for row in result.placements) == ["example", "second"]
    assert (result.homes[0].placements, result.homes[0].unnamed) == (2, 2)
    assert not {path for path in read if alike in path.parents}


def test_a_link_into_another_listed_folder_is_compared_only_under_the_same_name(
    world: World,
) -> None:
    home, other = world.home("mine"), world.home("other")
    home.skills_dir.mkdir(parents=True)
    shutil.copytree(world.root / "skills/example", other.skills_dir / "example")
    shutil.copytree(world.root / "skills/example", other.skills_dir / "kept-aside")
    (home.skills_dir / "example").symlink_to(other.skills_dir / "example")
    (home.skills_dir / "second").symlink_to(other.skills_dir / "kept-aside")
    result, read = reads(world, home, other)
    found = rows(result)
    # The other folder's own entry of that name is a placement the listing compares anyway.
    assert facts(found["mine", "example"]) == ("other_link", "match", None, "none")
    assert facts(found["other", "example"]) == ("directory", "match", None, "none")
    assert facts(found["mine", "second"]) == (
        "other_link",
        "not_compared",
        "skill_target_foreign",
        "none",
    )
    assert not {
        path for path in read if other.skills_dir / "kept-aside" in path.parents
    }


def test_a_checkout_link_is_one_by_its_record_also_when_the_checkout_is_gone(
    world: World,
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    assert facts(rows(world.list(home))["linked", "example"])[0] == "checkout_link"
    # A link made by hand with the same text, where no record is, proves nothing.
    bare = world.home("bare")
    bare.skills_dir.mkdir(parents=True)
    (bare.skills_dir / "example").symlink_to(world.checkout / "skills/example")
    assert facts(rows(world.list(bare))["bare", "example"]) == (
        "other_link",
        "not_compared",
        "skill_target_foreign",
        "none",
    )

    shutil.rmtree(world.checkout / "skills/example")
    row = rows(world.list(home))["linked", "example"]
    assert (row.kind, row.match, row.record != "none") == (
        "checkout_link",
        "target_missing",
        True,
    )
    shutil.rmtree(world.checkout)
    for name in ("example", "second"):
        row = rows(world.list(home))["linked", name]
        assert (row.kind, row.match, row.record != "none") == (
            "checkout_link",
            "target_missing",
            True,
        )
        assert row.target == world.checkout / "skills" / name
        assert row.resolves_to is None


def test_a_records_folder_that_is_a_link_is_not_followed_and_that_is_said(
    world: World,
) -> None:
    """The writers refuse a records folder reached through a link. The listing keeps the same rule."""
    home = world.home("linked")
    world.from_checkout(home)
    elsewhere = world.base / "records-elsewhere"
    world.state.rename(elsewhere)
    world.state.symlink_to(elsewhere)
    with pytest.raises(HarnessError) as refused:
        world.from_checkout(home)
    assert refused.value.code == "skill_locations_invalid"

    for census in (True, False):
        with mock.patch.object(files, "read_state", wraps=files.read_state) as read:
            result = placements.inventory(
                [home],
                state_dir=world.state,
                store=world.store,
                reference=world.reference,
                census=census,
            )
        assert result.records_reason == "skill_locations_invalid"
        assert result.records_read == (0 if census else None)
        # Not one record was read through the link, and each row says its record is unreadable.
        assert not read.call_args_list
        for row in result.placements:
            assert (row.record, row.receipt) == ("invalid", None)
            assert row.record_reason == "skill_receipt_folder_invalid"
            assert row.kind == "other_link"


def test_a_folder_a_bundle_does_not_list_is_not_part_of_that_bundle(
    world: World,
) -> None:
    """Lying inside a verified bundle's folder is not being one of its skills."""
    home = world.home("mine")
    home.skills_dir.mkdir(parents=True)
    older = world.base / "older"
    shutil.copytree(world.root / "skills/example", older / "skills/example")
    earlier = seal(older)
    bundle.emit(older, world.store, revision="b" * 40, pin=earlier)
    inside = world.store.root(earlier) / "skills"
    for name in ("second", "extra"):
        shutil.copytree(world.root / "skills/second", inside / name)
        (home.skills_dir / name).symlink_to(inside / name)
    (home.skills_dir / "example").symlink_to(inside / "example")

    result, read = reads(world, home)
    found = rows(result)
    # What the bundle lists is a link into a release.
    listed = found["mine", "example"]
    assert (facts(listed), listed.release_id) == (
        ("release_link", "match", None, "none"),
        earlier,
    )
    # A name the reference ships, leading to a folder the bundle does not list.
    assert (facts(found["mine", "second"]), found["mine", "second"].release_id) == (
        ("other_link", "not_compared", "skill_not_in_bundle", "none"),
        None,
    )
    assert not {path for path in read if inside / "second" in path.parents}
    # A name nothing knows is counted and not named.
    assert ("mine", "extra") not in found
    assert (result.homes[0].placements, result.homes[0].unnamed) == (2, 1)


def test_a_record_vouches_for_the_place_its_text_names_and_no_further(
    world: World,
) -> None:
    """The folder a recorded link names is replaced by a link to another folder of the same name."""
    home = world.home("linked")
    world.from_checkout(home)
    named = world.checkout / "skills/example"
    private = world.base / "private/example"
    shutil.copytree(named, private)
    shutil.rmtree(named)
    named.symlink_to(private)

    result, read = reads(world, home)
    row = rows(result)["linked", "example"]
    # Still the harness's recorded link. What its text names now leads on, and that is not read.
    assert facts(row) == (
        "checkout_link",
        "not_compared",
        "skill_target_relinked",
        "equal_unproven",
    )
    assert (row.target, row.resolves_to) == (named, private)
    assert not {path for path in read if private in path.parents}
    assert facts(rows(result)["linked", "second"])[:2] == ("checkout_link", "match")

    # One step up: the tree's own `skills` folder replaced by a link to another one.
    named.unlink()
    shutil.copytree(private, named)
    assert facts(rows(world.list(home))["linked", "example"])[:2] == (
        "checkout_link",
        "match",
    )
    moved = world.base / "private-skills"
    (world.checkout / "skills").rename(moved)
    (world.checkout / "skills").symlink_to(moved)
    result, read = reads(world, home)
    for name in ("example", "second"):
        assert facts(rows(result)["linked", name])[:3] == (
            "checkout_link",
            "not_compared",
            "skill_target_relinked",
        )
    assert not {path for path in read if moved in path.parents}


def relink(world: World, home: skills.Home, name: str, text: str) -> Path:
    """Replace a placed link by one with another text, and make its record name that text."""
    link = home.skills_dir.resolve() / name
    link.unlink()
    link.symlink_to(text)
    placed = ownership.identify(link)
    assert placed is not None
    dest = world.dest(home, name)
    dest.receipt.write_text(
        json.dumps(
            ownership.Receipt(
                dest.key, name, placed, world.pin, 1, None, True
            ).document()
        )
    )
    dest.receipt.chmod(0o600)
    return link


def test_the_place_a_text_names_is_found_as_the_system_finds_it(world: World) -> None:
    """`..` after a link goes up from where the link led, not from where the link lies."""
    home = world.home("linked")
    world.from_checkout(home)
    box = home.skills_dir.resolve().parent.parent
    # The text is `../../hop/../skills/example` and `hop` is a link to a folder elsewhere.
    # Tidied by its letters that reads `<box>/skills/example`. The system goes elsewhere.
    elsewhere = world.base / "elsewhere"
    (elsewhere / "deep").mkdir(parents=True)
    led_to = elsewhere / "skills/example"
    shutil.copytree(world.checkout / "skills/example", led_to)
    (box / "hop").symlink_to(elsewhere / "deep")
    link = relink(world, home, "example", "../../hop/../skills/example")
    assert Path(os.path.realpath(link)) == led_to

    # Nothing lies where the letters point: the link is live and is compared where it leads.
    row = rows(world.list(home))["linked", "example"]
    assert facts(row) == ("checkout_link", "match", None, "equal_unproven")
    assert row.target == row.resolves_to == led_to

    # A folder that matches the release lies where the letters point, and the
    # folder the link leads to has other content. Only the second is the placement.
    decoy = box / "skills/example"
    shutil.copytree(world.checkout / "skills/example", decoy)
    (led_to / "SKILL.md").write_text("Something else.\n")
    result, read = reads(world, home)
    row = rows(result)["linked", "example"]
    assert facts(row)[:2] == ("checkout_link", "differs")
    assert row.target == row.resolves_to == led_to
    assert not {path for path in read if decoy in path.parents}


def test_the_folder_compared_is_exactly_the_folder_the_link_leads_to(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The place found from the text and the place the link leads to are looked up apart.

    Where the two do not agree, something changed between the looks or one of
    them is wrong. Neither folder is opened then.
    """
    home = world.home("linked")
    world.from_checkout(home)
    link = home.skills_dir.resolve() / "example"
    third = world.base / "third/skills/example"
    shutil.copytree(world.checkout / "skills/example", third)
    real_realpath = os.path.realpath

    def another(path: object, **kwargs: object) -> str:
        if Path(os.fspath(path)) == link:  # type: ignore[arg-type]
            return str(third)
        return real_realpath(path, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", another)
        result, read = reads(world, home)
    row = rows(result)["linked", "example"]
    assert facts(row)[:3] == ("checkout_link", "not_compared", "skill_tree_changed")
    assert not {
        path
        for path in read
        if third in path.parents or world.checkout / "skills/example" in path.parents
    }
    assert facts(rows(result)["linked", "second"])[:2] == ("checkout_link", "match")


def test_a_broken_link_into_a_bundle_that_does_not_list_the_skill_is_no_release_link(
    world: World,
) -> None:
    home = world.home("mine")
    home.skills_dir.mkdir(parents=True)
    older = world.base / "older"
    shutil.copytree(world.root / "skills/example", older / "skills/example")
    earlier = seal(older)
    bundle.emit(older, world.store, revision="b" * 40, pin=earlier)
    inside = world.store.root(earlier) / "skills"
    # The bundle is there and verified. It lists neither name, and neither folder exists.
    (home.skills_dir / "second").symlink_to(inside / "second")
    (home.skills_dir / "ghost").symlink_to(inside / "ghost")
    # A bundle that is gone altogether is still named by the link's text alone.
    gone = world.store.releases / ("0" * 64) / "skills/example"
    (home.skills_dir / "example").symlink_to(gone)
    result = world.list(home)
    found = rows(result)
    row = found["mine", "second"]
    assert (facts(row), row.release_id) == (
        ("other_link", "target_missing", "skill_not_in_bundle", "none"),
        None,
    )
    assert ("mine", "ghost") not in found
    row = found["mine", "example"]
    assert (facts(row), row.release_id) == (
        ("release_link", "target_missing", None, "none"),
        "0" * 64,
    )
    assert (result.homes[0].placements, result.homes[0].unnamed) == (2, 1)


def test_a_tree_reached_through_a_linked_parent_is_still_compared(
    world: World,
) -> None:
    """A checkout under a linked folder, a home on a linked mount: a root is resolved once."""
    home = world.home("linked")
    world.from_checkout(home)
    # The tree's root itself becomes a link to where the tree really is.
    disk = world.base / "disk"
    disk.mkdir()
    world.checkout.rename(disk / "checkout")
    world.checkout.symlink_to(disk / "checkout")
    row = rows(world.list(home))["linked", "example"]
    assert facts(row) == ("checkout_link", "match", None, "equal_unproven")
    assert row.target == row.resolves_to == disk / "checkout/skills/example"

    # A folder above the root becomes a link, and the agent's folder is itself one.
    inner = world.base / "area/tree"
    shutil.copytree(disk / "checkout", inner)
    above = world.home("above")
    (world.base / "mount/above").mkdir(parents=True)
    above.skills_dir.symlink_to(world.base / "mount/above")
    placed = skills.check(
        inner,
        [above],
        pin=seal(inner),
        state_dir=world.state,
        checkout=True,
        repair=True,
    )
    assert placed.ok, placed.to_dict()
    (world.base / "area").rename(world.base / "area-real")
    (world.base / "area").symlink_to(world.base / "area-real")
    found = rows(world.list(home, above))
    for key in (("linked", "example"), ("above", "example"), ("above", "second")):
        assert facts(found[key]) == ("checkout_link", "match", None, "equal_unproven")


def test_the_tree_given_as_the_reference_is_read_only_where_it_really_is(
    world: World,
) -> None:
    home = world.home("previewed")
    home.skills_dir.mkdir(parents=True)
    named = bundle.candidate(world.checkout, seal(world.checkout))
    # Through a linked parent the link still leads into the tree itself.
    alias = world.base / "alias"
    alias.symlink_to(world.checkout)
    (home.skills_dir / "example").symlink_to(alias / "skills/example")
    # A place that only leads on to another folder of the skill's name is not the tree.
    private = world.base / "private/second"
    shutil.copytree(world.checkout / "skills/second", private)
    hop = world.base / "hop/skills"
    hop.mkdir(parents=True)
    (hop / "second").symlink_to(private)
    (home.skills_dir / "second").symlink_to(hop / "second")
    result, read = reads(world, home, reference=named)
    found = rows(result)
    assert facts(found["previewed", "example"]) == (
        "checkout_link",
        "match",
        None,
        "none",
    )
    assert facts(found["previewed", "second"]) == (
        "other_link",
        "not_compared",
        "skill_target_foreign",
        "none",
    )
    assert not {path for path in read if private in path.parents}


def test_a_record_that_cannot_tell_a_link_from_an_equal_one_is_not_called_current(
    world: World,
) -> None:
    """A link's record holds its text, owner and inode number. A link made later can have all three."""
    home = world.home("linked")
    world.from_checkout(home)
    link = home.skills_dir.resolve() / "example"
    row = rows(world.list(home))["linked", "example"]
    assert row.receipt is not None and row.receipt.identity.copy_id is None
    assert row.record == "equal_unproven"

    # Removed and made again by hand with the same text. Where the inode number
    # comes back the object equals its record again, and the report claims no
    # more for it than it did before.
    text, original = os.readlink(link), ownership.identify(link)
    for _ in range(64):
        link.unlink()
        link.symlink_to(text)
        if ownership.identify(link) == original:
            break
    equal = ownership.identify(link) == original
    result = world.list(home)
    assert rows(result)["linked", "example"].record == (
        "equal_unproven" if equal else "identity_changed"
    )
    counted = cast("dict[str, Any]", result.to_dict(str, str)["summary"])["receipts"]
    assert "current" not in counted and counted["equal_unproven"] >= 1


def test_a_link_into_the_tree_given_as_the_reference_needs_no_record(
    world: World,
) -> None:
    """`--release-root` names a tree: a link to its folder for the skill is told apart and compared."""
    home = world.home("previewed")
    home.skills_dir.mkdir(parents=True)
    (home.skills_dir / "example").symlink_to(world.checkout / "skills/example")
    (home.skills_dir / "second").symlink_to(world.checkout / "skills/example")
    named = bundle.candidate(world.checkout, seal(world.checkout))
    found = rows(world.list(home, reference=named))
    assert facts(found["previewed", "example"]) == (
        "checkout_link",
        "match",
        None,
        "none",
    )
    # The same folder under another skill's name is not that skill.
    assert facts(found["previewed", "second"]) == (
        "other_link",
        "not_compared",
        "skill_target_foreign",
        "none",
    )


def test_a_link_to_a_file_inside_a_listed_home_is_not_read_as_a_skill(
    world: World,
) -> None:
    first, second = world.home("first"), world.home("second")
    first.skills_dir.mkdir(parents=True)
    second.skills_dir.mkdir(parents=True)
    (first.skills_dir / "example").write_text("a file")
    (second.skills_dir / "example").symlink_to(first.skills_dir / "example")
    found = rows(world.list(first, second))
    assert facts(found["second", "example"]) == (
        "other_link",
        "not_compared",
        "skill_tree_type",
        "none",
    )


def test_a_checkout_that_moved_ahead_differs_from_the_release(world: World) -> None:
    home = world.home("linked")
    (world.checkout / "skills/example/references/note.md").write_text("Edited today.\n")
    world.from_checkout(home)
    assert world.checkout_pin != world.pin
    found = rows(world.list(home))
    assert facts(found["linked", "example"]) == (
        "checkout_link",
        "differs",
        "skill_file_size",
        "equal_unproven",
    )
    assert facts(found["linked", "second"])[1] == "match"
    document = world.list(home).to_dict(str, str)
    receipt = document["placements"][0]["receipt"]  # type: ignore[index]
    assert receipt["checkout"] is True and receipt["pins_reference"] is False


@needs_copy
def test_copies_report_drift_and_a_changed_identity_separately(world: World) -> None:
    home = world.home("copies", "copy")
    world.from_release(home)
    found = rows(world.list(home))
    assert facts(found["copies", "example"]) == ("copy", "match", None, "current")

    (home.skills_dir / "example/references/note.md").write_text("Write an exampel.\n")
    # Replaced by something that kept no record: same bytes, another object.
    moved = world.base / "aside"
    (home.skills_dir / "second").rename(moved)
    shutil.copytree(moved, home.skills_dir / "second")
    found = rows(world.list(home))
    assert facts(found["copies", "example"]) == (
        "copy",
        "differs",
        "skill_file_changed",
        "current",
    )
    assert facts(found["copies", "second"]) == (
        "copy",
        "match",
        None,
        "identity_changed",
    )


def test_records_that_are_unfinished_unreadable_or_orphaned(world: World) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    example, second = world.dest(home, "example"), world.dest(home, "second")
    held = example.read({})
    assert held is not None
    example.save(replace(held, pending=ownership.Pending(None, "stage", False, None)))
    second.receipt.write_text("{")
    found = rows(world.list(home))
    assert found["linked", "example"].record == "pending"
    assert (
        found["linked", "second"].record,
        found["linked", "second"].record_reason,
    ) == (
        "invalid",
        "skill_receipt_invalid",
    )

    # The placement is gone and its record stayed behind.
    example.save(held)
    (home.skills_dir / "example").unlink()
    gone = rows(world.list(home))["linked", "example"]
    assert facts(gone) == ("missing", "absent", None, "identity_changed")

    # A readable record filed under this placement that names another skill.
    second.receipt.unlink()
    second.save(replace(held, destination_key=second.key))
    other = rows(world.list(home))["linked", "second"]
    assert (other.record, other.record_reason) == ("invalid", "skill_receipt_invalid")
    assert other.receipt is None
    # A folder that holds only its lock is certain to hold no record.
    second.receipt.unlink()
    assert rows(world.list(home))["linked", "second"].record == "none"


def test_a_placement_known_only_by_an_unreadable_record_is_still_named(
    world: World,
) -> None:
    home = world.home("copies")
    home.skills_dir.mkdir(parents=True)
    shutil.copytree(world.root / "skills/example", home.skills_dir / "retired")
    (home.skills_dir / "private-folder").mkdir()
    dest = world.dest(home, "retired")
    dest.private.mkdir(parents=True, mode=0o700)
    dest.receipt.write_text("{")
    dest.receipt.chmod(0o600)
    old = bundle.Reference("installed", "no_bundle", "skill_bundle_unrecorded")
    result = world.list(home, reference=old)
    (row,) = result.placements
    assert (row.skill, row.kind, row.record, row.record_reason) == (
        "retired",
        "directory",
        "invalid",
        "skill_receipt_invalid",
    )
    assert [(view.placements, view.unnamed) for view in result.homes] == [(1, 1)]


def test_only_known_skills_are_named_and_the_rest_are_counted(world: World) -> None:
    home, other = world.home("linked"), world.home("other")
    shutil.copytree(
        world.checkout / "skills/example", world.checkout / "skills/retired"
    )
    world.from_checkout(home)
    for private in ("someone-elses-skill", "another-private-one"):
        (home.skills_dir / private).mkdir()
    (home.skills_dir / "private-link").symlink_to(world.base)
    # A link into a working copy that nothing records is one more private entry.
    (world.checkout / "skills/stray").mkdir()
    other.skills_dir.mkdir(parents=True)
    (other.skills_dir / "stray").symlink_to(world.checkout / "skills/stray")
    (other.skills_dir / "retired").mkdir()
    (other.skills_dir / "not a name").symlink_to(world.checkout / "skills/stray")
    # A link into a verified bundle is listed under its name, also when no record
    # names it and the reference release does not ship that skill.
    older = world.base / "older"
    shutil.copytree(world.root / "skills", older / "skills")
    shutil.copytree(older / "skills/example", older / "skills/dropped")
    earlier = seal(older)
    bundle.emit(older, world.store, revision="b" * 40, pin=earlier)
    (other.skills_dir / "dropped").symlink_to(
        world.store.root(earlier) / "skills/dropped"
    )

    result = world.list(home, other)
    found = rows(result)
    assert facts(found["linked", "retired"]) == (
        "checkout_link",
        "not_shipped",
        None,
        "equal_unproven",
    )
    assert ("other", "stray") not in found
    dropped = found["other", "dropped"]
    assert facts(dropped) == ("release_link", "not_shipped", None, "none")
    assert dropped.release_id == earlier
    # Known from another home's record, so the bare folder here is listed too.
    assert facts(found["other", "retired"]) == (
        "directory",
        "not_shipped",
        None,
        "none",
    )
    assert [(view.placements, view.unnamed) for view in result.homes] == [
        (3, 3),
        (4, 2),
    ]
    text = str(result.to_dict(str, str))
    for private in (
        "someone-elses-skill",
        "another-private-one",
        "private-link",
        "not a name",
        "stray",
    ):
        assert private not in text


def test_without_a_reference_every_row_says_so_and_records_supply_the_names(
    world: World,
) -> None:
    linked, plain, empty = (
        world.home("linked"),
        world.home("plain"),
        world.home("empty"),
    )
    world.from_checkout(linked)
    plain.skills_dir.mkdir(parents=True)
    shutil.copytree(world.root / "skills/example", plain.skills_dir / "example")
    (plain.skills_dir / "unknown-to-anyone").mkdir()
    empty.skills_dir.mkdir(parents=True)
    old = bundle.Reference(
        "installed", "no_bundle", "skill_bundle_unrecorded", REVISION
    )
    result = world.list(linked, plain, empty, reference=old)
    found = rows(result)
    assert {key: facts(row) for key, row in found.items()} == {
        ("linked", "example"): (
            "checkout_link",
            "no_reference",
            "skill_bundle_unrecorded",
            "equal_unproven",
        ),
        ("linked", "second"): (
            "checkout_link",
            "no_reference",
            "skill_bundle_unrecorded",
            "equal_unproven",
        ),
        # No record of its own: named because another home's record names the skill.
        ("plain", "example"): (
            "directory",
            "no_reference",
            "skill_bundle_unrecorded",
            "none",
        ),
    }
    assert [(view.placements, view.unnamed) for view in result.homes] == [
        (2, 0),
        (1, 1),
        (0, 0),
    ]
    assert result.hashed_files == 0
    document = result.to_dict(str, str)
    assert document["reference"] == {
        "source": "installed",
        "state": "no_bundle",
        "reason": "skill_bundle_unrecorded",
        "revision": REVISION,
        "release_id": None,
        "skills": None,
    }
    receipt = document["placements"][0]["receipt"]  # type: ignore[index]
    assert (
        receipt["pins_reference"] is None
        and receipt["release_id"] == world.checkout_pin
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="Root reads any folder.")
def test_a_home_that_cannot_be_read_is_reported_and_the_rest_are_listed(
    world: World,
) -> None:
    locked, fine = world.home("locked"), world.home("fine")
    world.from_release(fine)
    locked.skills_dir.mkdir(parents=True)
    locked.skills_dir.chmod(0)
    try:
        result = world.list(locked, fine)
    finally:
        locked.skills_dir.chmod(0o700)
    assert [(view.state, view.reason, view.placements) for view in result.homes] == [
        ("unreadable", "skill_tree_unreadable", 0),
        ("ok", None, 2),
    ]


def test_a_home_changing_under_the_listing_and_an_entry_that_cannot_be_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = world.home("released")
    world.from_release(home)
    real_identify = ownership.identify

    def identify(path: Path) -> ownership.Identity | None:
        if path.name == "second":
            raise PermissionError(13, "denied")
        return real_identify(path)

    with monkeypatch.context() as patch:
        patch.setattr(placements, "identify", identify)
        found = rows(world.list(home))
    assert facts(found["released", "example"])[:2] == ("release_link", "match")
    assert facts(found["released", "second"]) == (
        "other",
        "unreadable",
        "skill_tree_unreadable",
        "identity_changed",
    )

    # An entry that goes after the pass named it is simply not there any more.
    def vanished(path: Path) -> ownership.Identity | None:
        return None if path.name == "second" else real_identify(path)

    with monkeypatch.context() as patch:
        patch.setattr(placements, "identify", vanished)
        result = world.list(home, world.home("absent"))
    assert [(view.state, view.reason) for view in result.homes] == [
        ("ok", None),
        ("absent", None),
    ]
    assert facts(rows(result)["released", "second"])[:2] == ("missing", "absent")


def test_records_that_cannot_be_indexed_are_reported_not_hidden(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = world.home("released")
    world.from_release(home)

    def refused(
        state: Path, *, unread: set[str] | None = None
    ) -> dict[str, ownership.Receipt]:
        raise HarnessError("skill_tree_owner")

    monkeypatch.setattr(ownership, "records", refused)
    result = world.list(home)
    assert result.records_reason == "skill_tree_owner"
    assert result.to_dict(str, str)["records_reason"] == "skill_tree_owner"
    # Without the pass, each placement reads its own record through the usual checks.
    assert [row.record for row in result.placements] == [
        "equal_unproven",
        "equal_unproven",
    ]


def test_the_inventory_opens_nothing_for_writing_and_starts_no_process(
    world: World,
) -> None:
    released, linked, plain, broken = (
        world.home("released"),
        world.home("linked"),
        world.home("plain"),
        world.home("broken"),
    )
    world.from_release(released)
    world.from_checkout(linked)
    plain.skills_dir.mkdir(parents=True)
    shutil.copytree(world.root / "skills/example", plain.skills_dir / "example")
    (plain.skills_dir / "second").symlink_to(world.base / "gone")
    broken.skills_dir.mkdir(parents=True)
    (broken.skills_dir / "example").write_text("a file")
    world.dest(linked, "second").receipt.write_text("{")

    before = surface(world.base)
    with watched() as attempts:
        result = world.list(released, linked, plain, broken, world.home("absent"))
        candidate = bundle.candidate(world.root, world.pin)
        world.list(released, reference=candidate)
        result.to_dict(str, str)
    assert attempts == []
    assert surface(world.base) == before
    assert len(result.placements) == 8

    # The watch itself sees a write, a rename and a child process when one happens.
    with watched() as attempts:
        (world.base / "proof").write_text("x")
        (world.base / "proof").rename(world.base / "moved")
        child = os.posix_spawn(sys.executable, [sys.executable, "-c", "pass"], {})
        os.waitpid(child, 0)
    assert {"open-for-writing", "os.rename", "os.posix_spawn"} <= set(attempts)


@pytest.mark.parametrize("count", [1, 1000])
def test_one_pass_per_home_and_no_process_at_one_placement_and_at_a_thousand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    release = tmp_path / "release"
    for number in range(count):
        skill = release / "skills" / f"skill-{number:04d}"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: skill-{number:04d}\n---\n")
    pin = seal(release)
    reference = bundle.candidate(release, pin)
    store = bundle.Store(
        tmp_path / "data/skill-releases", tmp_path / "data/skill-revisions"
    )
    state = tmp_path / "state"
    folders, links = tmp_path / "homes/folders", tmp_path / "homes/links"
    shutil.copytree(release / "skills", folders)
    (folders / "manifest.json").unlink()
    links.mkdir()
    state.mkdir(mode=0o700)
    # Every placement in the links home has a receipt. Those in the other have none.
    for name in reference.manifest.skills if reference.manifest else ():
        (links / name).symlink_to(folders / name)
        dest = ownership.Destination(links / name, state, links / name, None, "link")
        placed = ownership.identify(dest.path)
        assert placed is not None
        dest.private.mkdir(mode=0o700)
        dest.receipt.write_text(
            json.dumps(
                ownership.Receipt(dest.key, name, placed, pin, 1, None).document()
            )
        )
        dest.receipt.chmod(0o600)
    homes = [skills.Home("folders", folders), skills.Home("links", links)]
    receipt_reads = 0
    real_read_state = files.read_state

    def read_state(path: Any, **kwargs: Any) -> Any:
        nonlocal receipt_reads
        receipt_reads += str(path).endswith("receipt.json")
        return real_read_state(path, **kwargs)

    monkeypatch.setattr(files, "read_state", read_state)

    listed: Counter[tuple[int, int]] = Counter()
    real_listdir, real_scandir = os.listdir, os.scandir

    def identity(target: Any) -> tuple[int, int]:
        info = os.fstat(target) if isinstance(target, int) else os.stat(target)
        return info.st_dev, info.st_ino

    def listdir(target: Any = ".") -> list[Any]:
        listed[identity(target)] += 1
        return cast("list[Any]", real_listdir(target))

    def scandir(target: Any = ".") -> Any:
        listed[identity(target)] += 1
        return real_scandir(target)

    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(os, "scandir", scandir)
    with watched() as attempts:
        result = placements.inventory(
            homes, state_dir=state, store=store, reference=reference
        )
    monkeypatch.undo()

    assert attempts == []
    assert len(result.placements) == 2 * count
    assert Counter(row.match for row in result.placements) == {"match": 2 * count}
    # One pass over each home and one over the records, whatever the number of skills.
    assert listed[identity(folders)] == 1
    assert listed[identity(links)] == 1
    assert listed[identity(state)] == 1
    # Beyond those three, one listing per skill folder: each tree is read once,
    # although two placements reach it.
    assert sum(listed.values()) == 3 + count
    assert result.hashed_files == count
    # Each receipt is read once, in the pass, and never again for its placement.
    assert Counter(row.record for row in result.placements) == {
        "equal_unproven": count,
        "none": count,
    }
    assert receipt_reads == count


@pytest.mark.parametrize("count", [1, 1000])
def test_work_follows_what_the_harness_knows_not_what_lies_in_a_folder(
    world: World, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    """Ignored leftovers in a skill's folder, other entries in an agent's folder, other placements' records."""
    home = world.home("linked")
    world.from_checkout(home)
    folder = home.skills_dir.resolve()
    placed = ownership.identify(folder / "example")
    assert placed is not None
    for number in range(count):
        (world.checkout / "skills/example" / f"left-{number}.pyc").touch()
        (folder / f"plain-{number}").touch()
        gone = world.base / f"gone-{number}" / "example"
        other = ownership.Destination(gone, world.state, gone, None, "link", True)
        other.private.mkdir(mode=0o700)
        other.receipt.write_text(
            json.dumps(
                ownership.Receipt(
                    other.key, "example", placed, world.pin, 1, None, True
                ).document()
            )
        )
        other.receipt.chmod(0o600)

    looked: Counter[str] = Counter()
    listed: Counter[tuple[int, int]] = Counter()
    real_stat, real_lstat = os.stat, os.lstat
    real_listdir, real_scandir, real_read_state = (
        os.listdir,
        os.scandir,
        files.read_state,
    )

    def note(name: Any) -> None:
        last = os.fsdecode(name).rsplit("/", 1)[-1] if not isinstance(name, int) else ""
        looked["leftover"] += last.endswith(".pyc")
        looked["plain"] += last.startswith("plain-")

    def stat_(name: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        note(name)
        return real_stat(name, *args, **kwargs)

    def lstat_(name: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        note(name)
        return real_lstat(name, *args, **kwargs)

    def identity(target: Any) -> tuple[int, int]:
        info = real_stat(target) if not isinstance(target, int) else os.fstat(target)
        return info.st_dev, info.st_ino

    def listdir(target: Any = ".") -> list[Any]:
        listed[identity(target)] += 1
        return cast("list[Any]", real_listdir(target))

    def scandir(target: Any = ".") -> Any:
        listed[identity(target)] += 1
        return real_scandir(target)

    def read_state(path: Any, **kwargs: Any) -> Any:
        looked["record"] += str(path).endswith("receipt.json")
        return real_read_state(path, **kwargs)

    def run(**more: Any) -> placements.Inventory:
        looked.clear()
        listed.clear()
        with monkeypatch.context() as patch:
            patch.setattr(os, "stat", stat_)
            patch.setattr(os, "lstat", lstat_)
            patch.setattr(os, "listdir", listdir)
            patch.setattr(os, "scandir", scandir)
            patch.setattr(files, "read_state", read_state)
            return placements.inventory(
                [home],
                state_dir=world.state,
                store=world.store,
                reference=world.reference,
                **more,
            )

    # The census lists each folder once and reads every record once, and says so.
    census = run()
    # Names and listed types only: no entry it does not know is looked at again,
    # and no ignored leftover is looked at at all.
    assert (looked["plain"], looked["leftover"]) == (0, 0)
    # A working copy may hold a few leftovers. Beyond the allowance the folder is not
    # compared, and that is said, instead of the walk going on for as long as there are any.
    expected = (
        ("checkout_link", "match", None)
        if count <= tree.LEFTOVERS
        else ("checkout_link", "not_compared", "skill_tree_leftovers")
    )
    found = rows(census)
    assert facts(found["linked", "example"])[:3] == expected
    assert facts(found["linked", "second"])[:3] == ("checkout_link", "match", None)
    assert (census.entries_listed, census.records_read) == (2 + count, 2 + count)
    assert census.homes[0].unnamed == count
    assert listed[identity(folder)] == 1 and listed[identity(world.state)] == 1
    assert looked["record"] == 2 + count

    # Asked only about the release's skills, nothing is listed and each record is
    # read by its own key: the same work at one and at a thousand.
    known = run(census=False)
    assert {key: facts(row) for key, row in rows(known).items()} == {
        key: facts(row) for key, row in found.items()
    }
    assert listed[identity(folder)] == 0 and listed[identity(world.state)] == 0
    assert (looked["plain"], looked["leftover"], looked["record"]) == (0, 0, 2)
    assert (known.entries_listed, known.records_read) == (None, None)
    assert (known.homes[0].placements, known.homes[0].unnamed) == (2, None)
    document = known.to_dict(str, str)
    assert document["census"] is None
    assert census.to_dict(str, str)["census"] == {
        "entries_listed": 2 + count,
        "records_read": 2 + count,
    }


def test_the_allowance_for_leftovers_is_exact_and_only_bounds_a_bounded_walk(
    world: World,
) -> None:
    home = world.home("linked")
    world.from_checkout(home)
    skill = world.checkout / "skills/example"
    (skill / "__pycache__").mkdir()
    for number in range(2_000):
        (skill / "__pycache__" / f"deep-{number}.pyc").touch()
    for number in range(tree.LEFTOVERS - 1):
        (skill / "references" / f".note-{number}.swp").touch()
    # A cache folder is one leftover however much it holds: it is never entered.
    assert facts(rows(world.list(home))["linked", "example"])[:2] == (
        "checkout_link",
        "match",
    )
    (skill / ".DS_Store").touch()
    assert facts(rows(world.list(home))["linked", "example"])[:3] == (
        "checkout_link",
        "not_compared",
        "skill_tree_leftovers",
    )
    # A walk without a bound is the writers' and the validator's: it still sees all of the skill.
    assert sorted(tree.inventory(skill, checkout=True)) == [
        "SKILL.md",
        "references/note.md",
    ]
    assert world.home("absent").skills_dir.exists() is False
    absent = placements.inventory(
        [world.home("absent")],
        state_dir=world.state,
        store=world.store,
        reference=world.reference,
        census=False,
    )
    assert [(view.state, view.placements) for view in absent.homes] == [("absent", 0)]
    assert absent.placements == ()


def test_a_folder_larger_than_the_release_stops_the_walk_where_that_is_certain(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = world.home("plain")
    home.skills_dir.mkdir(parents=True)
    big = home.skills_dir / "example"
    shutil.copytree(world.root / "skills/example", big)
    for number in range(5_000):
        (big / "references" / f"extra-{number:05d}.md").write_bytes(b"")
    heavy = home.skills_dir / "second"
    shutil.copytree(world.root / "skills/second", heavy)
    (heavy / "references/note.md").write_bytes(b"x" * 1_000_000)

    looked: list[str] = []
    opened: list[str] = []
    real_stat, real_open = os.stat, os.open

    def stat_(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if kwargs.get("dir_fd") is not None and not kwargs.get("follow_symlinks", True):
            looked.append(str(path))
        return real_stat(path, *args, **kwargs)

    def open_(path: Any, *args: Any, **kwargs: Any) -> int:
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_)
    monkeypatch.setattr(os, "open", open_)
    result = world.list(home)
    monkeypatch.undo()
    found = rows(result)
    assert facts(found["plain", "example"]) == (
        "directory",
        "differs",
        "skill_tree_entries",
        "none",
    )
    assert facts(found["plain", "second"]) == (
        "directory",
        "differs",
        "skill_file_size",
        "none",
    )
    # A file is read only when its size is the release's: the megabyte is never
    # opened, and the one file read is the small entry beside it.
    assert "note.md" not in opened and opened.count("SKILL.md") == 1
    assert result.hashed_files == 1
    # The release allows three entries per skill: two files and one folder. The
    # home pass looks at its two entries. The walk of the large folder stops at
    # the fourth entry instead of the five thousandth.
    walked = [name for name in looked if name not in ("example", "second")]
    assert len(walked) <= 2 * (3 + 1)
    assert sum(1 for name in walked if name.startswith("extra-")) <= 3


@pytest.mark.parametrize(
    "damage", ["none", "missing", "changed", "smaller", "swapped", "link", "leftover"]
)
def test_a_bounded_comparison_agrees_with_a_full_one_inside_the_allowance(
    world: World, damage: str
) -> None:
    folder = world.base / "copy"
    shutil.copytree(world.root / "skills/example", folder)
    note = folder / "references/note.md"
    if damage == "missing":
        note.unlink()
    elif damage == "changed":
        note.write_text("Write an exampel.\n")
    elif damage == "smaller":
        note.write_text("Short.\n")
    elif damage == "swapped":
        note.rename(note.with_name("other.md"))
    elif damage == "link":
        note.unlink()
        note.symlink_to("../SKILL.md")
    elif damage == "leftover":
        note.unlink()
        (folder / "references/.DS_Store").write_bytes(b"")
    assert world.reference.manifest is not None
    expected = world.reference.manifest.skills["example"]
    for checkout in (False, True):
        full = Visit(checkout=checkout).compare(folder, world.pin, expected)
        bounded = Visit(checkout=checkout).compare(
            folder, world.pin, expected, bounded=True
        )
        assert bounded == full
        assert (full is None) == (damage == "none")


def test_the_allowance_counts_each_file_and_each_folder_that_holds_one() -> None:
    assert tree.allowance(["SKILL.md", "a/b/c.md", "a/d.md"]) == 3 + 2
    assert tree.allowance([]) == 0
