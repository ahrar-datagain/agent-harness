"""A release carries its skills: emission, immutability, records and the installed reference."""

import hashlib
import json
import os
import shutil
import stat
import threading
from pathlib import Path

import pytest

from harness_core import files, installation, paths, skills
from harness_core.errors import HarnessError
from harness_core.skills import bundle, swap

REVISION = "a" * 40
OTHER = "b" * 40


def seal(root: Path) -> str:
    data = skills.build_manifest(root, harness_version="1.0.0")
    (root / "skills/manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def code_of(call: object, *args: object, **kwargs: object) -> str:
    with pytest.raises(HarnessError) as caught:
        call(*args, **kwargs)  # type: ignore[operator]
    return caught.value.code


@pytest.fixture
def store(tmp_path: Path) -> bundle.Store:
    return bundle.Store(
        tmp_path / "data/skill-releases", tmp_path / "data/skill-revisions"
    )


def install(revision: str) -> paths.HarnessPaths:
    """A managed launcher whose release record names ``revision``. No wheels are needed."""
    config = paths.resolve()
    prefix = config.data / "runtime" / ("1" * 40)
    binary = prefix / "bin/harness"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.touch()
    launcher = config.home / ".local/bin/harness"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    if not launcher.is_symlink():
        launcher.symlink_to(binary)
    files.atomic_write(
        prefix / "release.json",
        json.dumps({"installed_revision": revision}).encode(),
    )
    return config


def test_emit_publishes_one_verified_bundle_named_by_its_digest(
    release: Path, store: bundle.Store
) -> None:
    pin = seal(release)
    first = bundle.emit(release, store, revision=REVISION, pin=pin)
    assert first == bundle.Emitted(REVISION, pin, True, True, 1, 2)
    root = store.root(pin)
    assert root == store.releases / pin
    for rel in ("manifest.json", "example/SKILL.md", "example/references/note.md"):
        assert (root / "skills" / rel).read_bytes() == (
            release / "skills" / rel
        ).read_bytes()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    record = store.record(REVISION)
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert json.loads(record.read_bytes()) == {
        "schema": "agent-harness/skill-revision/1",
        "revision": REVISION,
        "release_id": pin,
    }
    assert bundle.recorded(store, REVISION) == pin
    # Only the bundle and the lock files remain. No stage, no probe folder.
    assert sorted(p.name for p in store.releases.iterdir() if p.is_dir()) == [pin]

    before = {p: p.stat().st_mtime_ns for p in root.rglob("*")}
    again = bundle.emit(release, store, revision=REVISION, pin=pin)
    assert (again.published, again.recorded) == (False, False)
    # A release that changes no skill reuses the bundle and only adds its record.
    reuse = bundle.emit(release, store, revision=OTHER, pin=pin)
    assert (reuse.published, reuse.recorded) == (False, True)
    assert {p: p.stat().st_mtime_ns for p in root.rglob("*")} == before
    assert bundle.recorded(store, OTHER) == pin


def test_release_mode_accepts_a_digest_as_version_and_the_data_folder_as_root(
    release: Path, store: bundle.Store, tmp_path: Path
) -> None:
    pin = seal(release)
    bundle.emit(release, store, revision=REVISION, pin=pin)
    root = store.root(pin)
    home = skills.Home("example", tmp_path / "home")
    state = tmp_path / "state"
    placed = skills.repair(
        root, [home], pin=pin, state_dir=state, releases_root=store.releases
    )
    assert placed.ok and placed.rows[0].action == "restored"
    link = home.skills_dir / "example"
    assert os.readlink(link) == str(root / "skills/example")
    # Without any receipt the link is still ours: it points at an approved version.
    bare = skills.check(
        root,
        [home],
        pin=pin,
        state_dir=tmp_path / "no-receipts",
        releases_root=store.releases,
    )
    assert bare.ok and bare.rows[0].state == "ok"


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        ("pin", "skill_manifest_pin"),
        ("short_pin", "skill_manifest_pin"),
        ("no_manifest", "skill_manifest_missing"),
        ("editor_file", "skill_file_extra"),
        ("cache_folder", "skill_file_extra"),
        ("loose_file", "skill_source_changed"),
        ("unlisted_skill", "skill_source_changed"),
        ("changed", "skill_file_changed"),
        ("resized", "skill_file_size"),
        ("missing", "skill_file_missing"),
        ("link", "skill_tree_type"),
        ("revision", "skill_bundle_revision"),
    ],
)
def test_emit_refuses_all_but_the_approved_clean_tree_and_writes_nothing(
    release: Path, store: bundle.Store, damage: str, expected: str
) -> None:
    pin = seal(release)
    skill = release / "skills/example"
    revision = REVISION
    if damage == "pin":
        pin = "0" * 64
    elif damage == "short_pin":
        pin = pin[:40]
    elif damage == "no_manifest":
        (release / "skills/manifest.json").unlink()
    elif damage == "editor_file":
        (skill / ".DS_Store").write_bytes(b"x")
    elif damage == "cache_folder":
        (skill / "__pycache__").mkdir()
        (skill / "__pycache__/note.pyc").write_bytes(b"x")
    elif damage == "loose_file":
        (release / "skills/notes.txt").write_text("x")
    elif damage == "unlisted_skill":
        shutil.copytree(skill, release / "skills/second")
    elif damage == "changed":
        (skill / "references/note.md").write_text("Write an exampel.\n")
    elif damage == "resized":
        (skill / "references/note.md").write_text("Longer than before.\n")
    elif damage == "missing":
        (skill / "references/note.md").unlink()
    elif damage == "link":
        (skill / "references/alias.md").symlink_to("note.md")
    else:
        revision = REVISION[:12]
    assert code_of(bundle.emit, release, store, revision=revision, pin=pin) == expected
    assert not store.releases.parent.exists()


def test_a_published_bundle_is_never_repaired_or_replaced(
    release: Path, store: bundle.Store
) -> None:
    pin = seal(release)
    bundle.emit(release, store, revision=REVISION, pin=pin)
    published = store.root(pin) / "skills/example/SKILL.md"
    published.write_text("edited in place\n")
    with pytest.raises(HarnessError) as caught:
        bundle.emit(release, store, revision=OTHER, pin=pin)
    assert caught.value.code == "skill_bundle_damaged"
    assert caught.value.detail == {"reason": "skill_file_size"}
    assert published.read_text() == "edited in place\n"
    assert bundle.recorded(store, OTHER) is None


def test_a_revision_names_one_bundle_for_good(
    release: Path, store: bundle.Store
) -> None:
    pin = seal(release)
    bundle.emit(release, store, revision=REVISION, pin=pin)
    (release / "skills/example/references/note.md").write_text("Another release.\n")
    later = seal(release)
    assert later != pin
    assert (
        code_of(bundle.emit, release, store, revision=REVISION, pin=later)
        == "skill_bundle_revision_conflict"
    )
    assert not store.root(later).exists()
    assert bundle.recorded(store, REVISION) == pin
    assert bundle.emit(release, store, revision=OTHER, pin=later).published
    assert sorted(p.name for p in store.releases.iterdir() if p.is_dir()) == sorted(
        [pin, later]
    )


@pytest.mark.parametrize("record", ["garbage", "other_revision", "extra_key", "link"])
def test_an_unreadable_record_is_reported_and_never_rewritten(
    release: Path, store: bundle.Store, record: str
) -> None:
    pin = seal(release)
    bundle.emit(release, store, revision=REVISION, pin=pin)
    path = store.record(REVISION)
    good = json.loads(path.read_bytes())
    path.unlink()
    if record == "garbage":
        path.write_text("{")
    elif record == "other_revision":
        path.write_text(json.dumps(good | {"revision": OTHER}))
    elif record == "extra_key":
        path.write_text(json.dumps(good | {"approved": True}))
    else:
        path.symlink_to(store.record(OTHER))
    before = os.readlink(path) if path.is_symlink() else path.read_bytes()
    assert code_of(bundle.recorded, store, REVISION) == "skill_bundle_record_invalid"
    assert (
        code_of(bundle.emit, release, store, revision=REVISION, pin=pin)
        == "skill_bundle_record_invalid"
    )
    assert (os.readlink(path) if path.is_symlink() else path.read_bytes()) == before


def test_an_interrupted_emit_publishes_nothing_and_the_next_one_finishes(
    release: Path, store: bundle.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = seal(release)
    with monkeypatch.context() as patch:

        def stop(*_: object) -> None:
            raise RuntimeError("stop")

        patch.setattr(swap, "publish", stop)
        with pytest.raises(RuntimeError):
            bundle.emit(release, store, revision=REVISION, pin=pin)
    assert not store.root(pin).exists() and bundle.recorded(store, REVISION) is None
    assert not [p for p in store.releases.iterdir() if p.is_dir()]

    # A writer killed outright leaves its stage. The next one holds the lock and clears it.
    stage = store.releases / f".{pin}.stage"
    (stage / "skills/example").mkdir(parents=True)
    (stage / "skills/example/SKILL.md").write_text("half a copy")
    with monkeypatch.context() as patch:

        def die(*_: object) -> bool:
            raise RuntimeError("stop")

        # Published, then stopped before the record: the bundle is there and unrecorded.
        patch.setattr(bundle, "_record", die)
        with pytest.raises(RuntimeError):
            bundle.emit(release, store, revision=REVISION, pin=pin)
    assert not stage.exists() and store.root(pin).is_dir()
    assert bundle.recorded(store, REVISION) is None
    placed = bundle.emit(release, store, revision=REVISION, pin=pin)
    assert (placed.published, placed.recorded) == (False, True)


def test_a_name_taken_outside_the_lock_is_kept_and_reported(
    release: Path, store: bundle.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = seal(release)
    real = swap.publish

    def raced(stage: Path, destination: Path, new: str, old: str | None) -> None:
        destination.mkdir()
        (destination / "theirs").write_text("kept")
        real(stage, destination, new, old)

    monkeypatch.setattr(swap, "publish", raced)
    assert (
        code_of(bundle.emit, release, store, revision=REVISION, pin=pin)
        == "skill_bundle_conflict"
    )
    assert (store.root(pin) / "theirs").read_text() == "kept"
    assert not (store.releases / f".{pin}.stage").exists()
    assert bundle.recorded(store, REVISION) is None


def test_two_emits_at_once_publish_one_bundle(
    release: Path, store: bundle.Store
) -> None:
    pin = seal(release)
    start = threading.Barrier(2)
    results: list[bundle.Emitted | BaseException] = []

    def run(revision: str) -> None:
        start.wait()
        try:
            results.append(bundle.emit(release, store, revision=revision, pin=pin))
        except BaseException as failure:
            results.append(failure)

    workers = [threading.Thread(target=run, args=(r,)) for r in (REVISION, OTHER)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
    emitted = [r for r in results if isinstance(r, bundle.Emitted)]
    assert len(emitted) == 2, results
    assert sorted(r.published for r in emitted) == [False, True]
    assert all(r.recorded for r in emitted)
    assert sorted(p.name for p in store.releases.iterdir() if p.is_dir()) == [pin]


def test_the_installed_reference_follows_the_release_record(release: Path) -> None:
    pin = seal(release)
    config = paths.resolve()
    store = bundle.Store.of(config)
    assert store.releases == config.data.resolve() / "skill-releases"

    none = bundle.installed(config, store)
    assert (none.state, none.reason) == ("no_release", "runtime_unreadable")
    assert none.manifest is None and none.revision is None
    # A launcher that leads into a checkout or anywhere else is not an installation.
    elsewhere = config.home / "checkout/.venv/bin/harness"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.touch()
    launcher = config.home / ".local/bin/harness"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(elsewhere)
    unmanaged = bundle.installed(config, store)
    assert (unmanaged.state, unmanaged.reason) == ("no_release", "unmanaged_launcher")
    launcher.unlink()

    install(REVISION)
    found = installation.installed(config)
    assert found.revision == REVISION and found.reason is None
    assert found.prefix == (config.data / "runtime").resolve() / ("1" * 40)
    old = bundle.installed(config, store)
    # Every release installed before bundles existed looks like this.
    assert (old.state, old.reason, old.revision) == (
        "no_bundle",
        "skill_bundle_unrecorded",
        REVISION,
    )

    # Emitted for one revision while the record still names another: not installed yet.
    bundle.emit(release, store, revision=OTHER, pin=pin)
    assert bundle.installed(config, store).state == "no_bundle"
    install(OTHER)
    ready = bundle.installed(config, store)
    assert (ready.source, ready.state, ready.revision) == ("installed", "ok", OTHER)
    assert ready.release_id == pin and ready.root == store.root(pin)
    assert ready.manifest is not None and list(ready.manifest.skills) == ["example"]
    assert ready.to_dict() == {
        "source": "installed",
        "state": "ok",
        "reason": None,
        "revision": OTHER,
        "release_id": pin,
        "skills": 1,
    }

    (config.data / "runtime" / ("1" * 40) / "release.json").write_text("{}")
    lost = bundle.installed(config, store)
    assert (lost.state, lost.reason) == ("no_release", "installed_revision_unavailable")


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("folder_gone", "skill_manifest_missing"),
        ("file_changed", "skill_file_changed"),
        ("file_added", "skill_file_extra"),
        ("manifest_rebuilt", "skill_manifest_pin"),
        ("record_garbage", "skill_bundle_record_invalid"),
    ],
)
def test_a_damaged_installed_bundle_is_not_a_reference(
    release: Path, damage: str, reason: str
) -> None:
    pin = seal(release)
    config = install(REVISION)
    store = bundle.Store.of(config)
    bundle.emit(release, store, revision=REVISION, pin=pin)
    root = store.root(pin)
    note = root / "skills/example/references/note.md"
    if damage == "folder_gone":
        shutil.rmtree(root)
    elif damage == "file_changed":
        note.write_text("Write an exampel.\n")
    elif damage == "file_added":
        (note.parent / "more.md").write_text("x")
    elif damage == "manifest_rebuilt":
        # Self-consistent again, but no longer the approved digest.
        note.write_text("Rewritten and resealed.\n")
        seal(root)
    else:
        store.record(REVISION).write_text("[]")
    found = bundle.installed(config, store)
    assert (found.state, found.reason) == ("bundle_invalid", reason)
    assert found.manifest is None and found.revision == REVISION


def test_a_candidate_is_verified_exactly_as_a_source(release: Path) -> None:
    pin = seal(release)
    found = bundle.candidate(release, pin)
    assert (found.source, found.state, found.release_id) == ("candidate", "ok", pin)
    assert found.revision is None and found.root == release.resolve()
    (release / "skills/example/.DS_Store").write_bytes(b"x")
    assert code_of(bundle.candidate, release, pin) == "skill_file_extra"
    assert code_of(bundle.candidate, release, "0" * 64) == "skill_manifest_pin"
