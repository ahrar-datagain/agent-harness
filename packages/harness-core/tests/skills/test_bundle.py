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

from .test_placements import writable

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
    binary.chmod(0o700)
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
    # Every agent that links to it reads these files, so nobody writes in them.
    for path in (root, *root.rglob("*")):
        assert stat.S_IMODE(path.stat().st_mode) & 0o222 == 0
    assert stat.S_IMODE(root.stat().st_mode) == 0o500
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
    published = writable(store.root(pin)) / "skills/example/SKILL.md"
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
    code = (
        "skill_bundle_record_linked"
        if record == "link"
        else "skill_bundle_record_invalid"
    )
    assert code_of(bundle.recorded, store, REVISION) == code
    assert code_of(bundle.emit, release, store, revision=REVISION, pin=pin) == code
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


@pytest.mark.skipif(os.geteuid() == 0, reason="Root writes into any folder.")
def test_nothing_is_published_while_the_record_has_nowhere_to_go(
    release: Path, store: bundle.Store
) -> None:
    """The record is written last, so its folder is made sure of before the bundle appears."""
    pin = seal(release)
    store.revisions.mkdir(parents=True, mode=0o500)
    try:
        assert (
            code_of(bundle.emit, release, store, revision=REVISION, pin=pin)
            == "file_permission_denied"
        )
        # Refused before anything else is made: not even the folder for bundles.
        assert not os.path.lexists(store.releases)
    finally:
        store.revisions.chmod(0o700)
    placed = bundle.emit(release, store, revision=REVISION, pin=pin)
    assert (placed.published, placed.recorded) == (True, True)


@pytest.mark.skipif(os.geteuid() == 0, reason="Root removes from any folder.")
def test_a_stage_copied_from_read_only_folders_is_cleared_after_a_failure(
    release: Path, store: bundle.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release tree may be read-only. Its folder modes are copied, and the stage must still go."""
    pin = seal(release)
    folders = [
        release / "skills/example/references",
        release / "skills/example",
        release / "skills",
    ]
    stage = store.releases / f".{pin}.stage"
    for folder in folders:
        folder.chmod(0o555)
    try:
        with monkeypatch.context() as patch:

            def stop(*_: object) -> None:
                raise RuntimeError("stop")

            patch.setattr(swap, "publish", stop)
            # The failure that happened is the one reported, not a failure to clean up after it.
            with pytest.raises(RuntimeError, match="stop"):
                bundle.emit(release, store, revision=REVISION, pin=pin)
        assert not os.path.lexists(stage) and not store.root(pin).exists()

        # A writer killed outright leaves such a stage behind. The next one clears it.
        (stage / "skills/example").mkdir(parents=True)
        (stage / "skills/example/SKILL.md").write_text("half a copy")
        for folder in (stage / "skills/example", stage / "skills", stage):
            folder.chmod(0o555)
        placed = bundle.emit(release, store, revision=REVISION, pin=pin)
        assert (placed.published, placed.recorded) == (True, True)
        assert not os.path.lexists(stage)
        # The bundle is the tree as it was, but for the permission to write.
        inside = store.root(pin) / "skills/example"
        assert stat.S_IMODE(inside.stat().st_mode) == 0o555
        assert stat.S_IMODE(store.root(pin).stat().st_mode) == 0o500
        bundle.verified(store.root(pin), pin)
    finally:
        for folder in (*reversed(folders), stage / "skills", stage):
            if folder.is_dir():
                folder.chmod(0o700)
        for folder in (
            sorted(store.releases.rglob("*")) if store.releases.is_dir() else []
        ):
            if folder.is_dir() and not folder.is_symlink():
                folder.chmod(0o700)

    # Something that is not a folder under the stage's name is never removed.
    other = seal_other(release)
    odd = store.releases / f".{other}.stage"
    odd.symlink_to(store.revisions)
    with pytest.raises(OSError):
        bundle.emit(release, store, revision=OTHER, pin=other)
    assert odd.is_symlink() and store.record(REVISION).is_file()


def test_stage_cleanup_after_rename_and_failed_parent_sync(
    release: Path, store: bundle.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = seal(release)
    stage = store.releases / f".{pin}.stage"
    published = store.root(pin)
    source = release / "skills/example"
    source.chmod(0o555)
    sync = os.fsync

    def fail_after_rename(fd: int) -> None:
        if published.exists() and not stage.exists():
            assert os.path.samestat(store.releases.stat(), os.fstat(fd))
            raise OSError("parent sync failed")
        sync(fd)

    try:
        with monkeypatch.context() as change:
            change.setattr(os, "fsync", fail_after_rename)
            with pytest.raises(OSError, match="parent sync failed"):
                bundle.emit(release, store, revision=REVISION, pin=pin)
        assert not os.path.lexists(stage)
        assert stat.S_IMODE((published / "skills/example").stat().st_mode) == 0o555
        assert (published / "skills/example/SKILL.md").read_bytes() == (
            source / "SKILL.md"
        ).read_bytes()
        assert bundle.recorded(store, REVISION) is None
        retry = bundle.emit(release, store, revision=REVISION, pin=pin)
        assert (retry.published, retry.recorded) == (False, True)
    finally:
        source.chmod(0o700)
        if (published / "skills/example").exists():
            (published / "skills/example").chmod(0o700)


def test_stage_recreated_before_failure_is_not_cleared(
    release: Path, store: bundle.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = seal(release)
    stage = store.releases / f".{pin}.stage"

    def substitute(path: Path, *_: object) -> None:
        path.rename(path.with_name("previous"))
        path.mkdir()
        (path / "keep").write_text("other")
        raise RuntimeError("interrupted")

    monkeypatch.setattr(swap, "publish", substitute)
    with pytest.raises(HarnessError) as caught:
        bundle.emit(release, store, revision=REVISION, pin=pin)
    assert caught.value.code == "file_identity_changed"
    assert (stage / "keep").read_text() == "other"


def test_the_records_folder_is_made_sure_of_again_under_the_lock(
    release: Path, store: bundle.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What happens to the records folder while a publish holds the lock."""
    real = bundle.verified

    def during(stage: Path, act: object) -> object:
        def verified(root: Path, digest: str) -> object:
            if root == stage:
                act()  # type: ignore[operator]
            return real(root, digest)

        return verified

    # Removed: it is made again, the bundle is published and its record is written.
    pin = seal(release)
    bundle.emit(release, store, revision=OTHER, pin=pin)
    shutil.rmtree(writable(store.root(pin)))
    stage = store.releases / f".{pin}.stage"
    with monkeypatch.context() as patch:
        patch.setattr(
            bundle, "verified", during(stage, lambda: shutil.rmtree(store.revisions))
        )
        placed = bundle.emit(release, store, revision=REVISION, pin=pin)
    assert (placed.published, placed.recorded) == (True, True)
    assert bundle.recorded(store, REVISION) == pin

    # Made unusable: the publish stops before the bundle appears, and its stage is cleared.
    other = seal_other(release)
    stage = store.releases / f".{other}.stage"

    def spoil() -> None:
        shutil.rmtree(store.revisions)
        store.revisions.write_text("not a folder")

    with monkeypatch.context() as patch:
        patch.setattr(bundle, "verified", during(stage, spoil))
        assert (
            code_of(bundle.emit, release, store, revision="c" * 40, pin=other)
            == "file_unsafe"
        )
    assert not os.path.lexists(store.root(other)) and not os.path.lexists(stage)


@pytest.mark.parametrize("record", ["corrupt", "unreadable", "link"])
def test_a_bad_release_record_keeps_the_installation_unreadable(
    release: Path, record: str
) -> None:
    config = install(REVISION)
    found = installation.installed(config)
    assert found.prefix is not None and found.revision == REVISION
    path = found.prefix / "release.json"
    if record == "corrupt":
        path.write_text("{")
    elif record == "link":
        path.rename(path.with_suffix(".saved"))
        path.symlink_to(path.with_suffix(".saved"))
    else:
        if os.geteuid() == 0:
            pytest.skip("Root can read a mode-zero file")
        path.chmod(0)
    assert installation.installed(config) == (None, None, "runtime_unreadable")


def test_a_launcher_file_that_is_not_the_users_own_is_no_installation(
    release: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launcher is checked like the folders above it and the record beside it."""
    config = install(REVISION)
    assert installation.installed(config).revision == REVISION
    real = os.stat

    def someone_elses(path: object, *args: object, **kwargs: object) -> os.stat_result:
        info = real(path, *args, **kwargs)  # type: ignore[arg-type]
        if path == "harness" and kwargs.get("dir_fd") is not None:
            return os.stat_result(
                (
                    info.st_mode,
                    info.st_ino,
                    info.st_dev,
                    info.st_nlink,
                    info.st_uid + 1,
                    info.st_gid,
                    info.st_size,
                    int(info.st_atime),
                    int(info.st_mtime),
                    int(info.st_ctime),
                )
            )
        return info

    monkeypatch.setattr(os, "stat", someone_elses)
    found = installation.installed(config)
    assert (found.prefix, found.revision, found.reason) == (
        None,
        None,
        "runtime_unreadable",
    )


def seal_other(release: Path) -> str:
    """Change the tree so that it is another release, and seal it."""
    (release / "skills/example/references/note.md").write_text(
        "Write another example.\n"
    )
    return seal(release)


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
    assert (none.state, none.reason) == ("unmanaged", "runtime_unreadable")
    assert none.manifest is None and none.revision is None
    # A launcher that leads into a checkout or anywhere else is not an installation.
    elsewhere = config.home / "checkout/.venv/bin/harness"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.touch()
    launcher = config.home / ".local/bin/harness"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(elsewhere)
    unmanaged = bundle.installed(config, store)
    assert (unmanaged.state, unmanaged.reason) == ("unmanaged", "unmanaged_launcher")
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
    "case",
    [
        "another_name",
        "deeper",
        "cannot_run",
        "not_a_file",
        "runtime_linked",
        "prefix_linked",
        "bin_linked",
        "binary_linked",
    ],
)
def test_an_installation_is_only_the_runtimes_own_launcher_that_can_run(
    release: Path, tmp_path: Path, case: str
) -> None:
    """Below the data folder nothing is reached through a link, and the launcher is `bin/harness`."""
    config = install(REVISION)
    store = bundle.Store.of(config)
    data = config.data
    prefix = data / "runtime" / ("1" * 40)
    launcher = config.home / ".local/bin/harness"
    assert installation.installed(config).revision == REVISION
    launcher.unlink()
    elsewhere = tmp_path / "elsewhere"
    expected = "runtime_linked"
    if case == "another_name":
        (prefix / "bin/ordinary").touch(mode=0o700)
        launcher.symlink_to(prefix / "bin/ordinary")
        expected = "unmanaged_launcher"
    elif case == "deeper":
        shutil.copytree(prefix, prefix / "inner")
        launcher.symlink_to(prefix / "inner/bin/harness")
        expected = "unmanaged_launcher"
    elif case == "cannot_run":
        (prefix / "bin/harness").chmod(0o600)
        launcher.symlink_to(prefix / "bin/harness")
        expected = "launcher_not_executable"
    elif case == "not_a_file":
        (prefix / "bin/harness").unlink()
        (prefix / "bin/harness").mkdir()
        launcher.symlink_to(prefix / "bin/harness")
        expected = "launcher_not_executable"
    elif case == "runtime_linked":
        (data / "runtime").rename(elsewhere)
        (data / "runtime").symlink_to(elsewhere)
        launcher.symlink_to(prefix / "bin/harness")
    elif case == "prefix_linked":
        shutil.copytree(prefix, elsewhere)
        (data / "runtime/current").symlink_to(elsewhere)
        launcher.symlink_to(data / "runtime/current/bin/harness")
    elif case == "bin_linked":
        (prefix / "bin").rename(elsewhere)
        (prefix / "bin").symlink_to(elsewhere)
        launcher.symlink_to(prefix / "bin/harness")
    else:
        (prefix / "bin/harness").rename(prefix / "bin/harness-real")
        (prefix / "bin/harness").symlink_to(prefix / "bin/harness-real")
        launcher.symlink_to(prefix / "bin/harness")

    found = installation.installed(config)
    assert (found.prefix, found.revision, found.reason) == (None, None, expected)
    reference = bundle.installed(config, store)
    # Only a launcher of somebody else's says that this machine has no release at all.
    assert (reference.state, reference.reason, reference.revision) == (
        "unmanaged" if expected == "unmanaged_launcher" else "no_release",
        expected,
        None,
    )


def test_a_launcher_is_judged_by_where_it_really_is(release: Path) -> None:
    """The user's launcher may be a chain of links. What counts is the file it ends at."""
    config = install(REVISION)
    prefix = config.data.resolve() / "runtime" / ("1" * 40)
    launcher = config.home / ".local/bin/harness"
    launcher.unlink()
    (config.data / "runtime/current").symlink_to(prefix)
    (config.home / "bin").mkdir()
    (config.home / "bin/harness").symlink_to(
        config.data / "runtime/current/bin/harness"
    )
    launcher.symlink_to(config.home / "bin/harness")
    found = installation.installed(config)
    assert (found.prefix, found.revision, found.reason) == (prefix, REVISION, None)


def test_the_data_folder_is_one_root_wherever_it_really_is(
    release: Path, tmp_path: Path
) -> None:
    """The data folder may be reached through a link: it is resolved once and is the anchor.

    Reading and publishing then use the same real folder, and below it no link is followed.
    """
    pin = seal(release)
    real = tmp_path / "disk/agent-harness"
    real.mkdir(parents=True, mode=0o700)
    config = paths.resolve()
    config.data.parent.mkdir(parents=True)
    config.data.symlink_to(real)
    store = bundle.Store.of(config)
    assert store.releases == real / "skill-releases"

    install(REVISION)
    found = installation.installed(config)
    assert (found.prefix, found.revision) == (real / "runtime" / ("1" * 40), REVISION)
    bundle.emit(release, store, revision=REVISION, pin=pin)
    assert sorted(path.name for path in real.iterdir()) == [
        "runtime",
        "skill-releases",
        "skill-revisions",
    ]
    assert bundle.installed(config, store).state == "ok"


@pytest.mark.parametrize("where", ["linked", "a_file"])
def test_a_revisions_folder_that_is_not_the_harness_own_folder_is_never_read(
    release: Path, store: bundle.Store, tmp_path: Path, where: str
) -> None:
    pin = seal(release)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    record = {"schema": bundle.SCHEMA, "revision": REVISION, "release_id": pin}
    (elsewhere / f"{REVISION}.json").write_text(json.dumps(record))
    (elsewhere / f"{REVISION}.json").chmod(0o600)
    store.revisions.parent.mkdir(parents=True)
    if where == "linked":
        store.revisions.symlink_to(elsewhere)
        code = "skill_bundle_record_linked"
    else:
        store.revisions.write_text("not a folder")
        code = "skill_bundle_record_invalid"
    before = sorted(path.name for path in elsewhere.iterdir())

    assert code_of(bundle.recorded, store, REVISION) == code
    # Publishing asks the record first, so it stops before it makes anything.
    assert code_of(bundle.emit, release, store, revision=REVISION, pin=pin) == code
    assert not os.path.lexists(store.releases)
    assert sorted(path.name for path in elsewhere.iterdir()) == before

    config = install(REVISION)
    linked = bundle.Store(store.releases, store.revisions)
    found = bundle.installed(config, linked)
    assert (found.state, found.reason, found.revision) == (
        "bundle_invalid",
        code,
        REVISION,
    )
    assert found.release_id is None and found.manifest is None


def is_managed(config: paths.HarnessPaths) -> bool:
    return installation.managed(config, installation.installed(config))


@pytest.mark.parametrize("record", ["garbage", "link", "missing"])
def test_a_machine_stays_a_managed_one_when_its_record_cannot_be_read(
    release: Path, record: str
) -> None:
    config = install(REVISION)
    prefix = (config.data / "runtime").resolve() / ("1" * 40)
    path = prefix / "release.json"
    path.unlink()
    if record == "garbage":
        path.write_text("{")
    elif record == "link":
        path.symlink_to(prefix / "bin/harness")
    found = installation.installed(config)
    # The machine has an installed release. Only its revision is unknown.
    assert found.revision is None and is_managed(config)
    assert found.reason == (
        "installed_revision_unavailable"
        if record == "missing"
        else "runtime_unreadable"
    )
    state = bundle.installed(config, bundle.Store.of(config))
    assert (state.state, state.reason) == ("no_release", found.reason)

    # No launcher at all: not a managed machine.
    (config.home / ".local/bin/harness").unlink()
    absent = bundle.installed(config, bundle.Store.of(config))
    assert (absent.state, absent.reason) == ("unmanaged", "runtime_unreadable")
    assert not is_managed(config)


@pytest.mark.parametrize("gone", ["launcher", "prefix", "mode", "linked", "loop"])
def test_a_machine_stays_a_managed_one_while_its_launcher_leads_nowhere(
    release: Path, gone: str
) -> None:
    """An upgrade replaces the files under the prefix. The machine is not an unmanaged one meanwhile."""
    config = install(REVISION)
    prefix = (config.data / "runtime").resolve() / ("1" * 40)
    launcher = config.home / ".local/bin/harness"
    if gone == "launcher":
        (prefix / "bin/harness").unlink()
    elif gone == "prefix":
        shutil.rmtree(prefix)
    elif gone == "mode":
        (prefix / "bin/harness").chmod(0o600)
    elif gone == "linked":
        (prefix / "bin").rename(config.data / "kept")
        (prefix / "bin").symlink_to(config.data / "kept")
    else:
        launcher.unlink()
        launcher.symlink_to(launcher)
    found = installation.installed(config)
    assert found.prefix is None and is_managed(config)
    reference, store = bundle.source(config)
    assert (reference.state, reference.reason) == ("no_release", found.reason)
    assert reference.manifest is None and store is not None

    # A link that dangles anywhere else is no installation.
    launcher.unlink()
    launcher.symlink_to(config.home / "checkout/.venv/bin/harness")
    assert not is_managed(config)
    assert bundle.source(config)[0].state == "unmanaged"


def test_a_managed_machine_whose_data_folder_is_elsewhere_has_no_usable_source(
    release: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = install(REVISION)

    def refused(cls: type[bundle.Store], config: paths.HarnessPaths) -> bundle.Store:
        raise HarnessError("skill_data_folder_changed")

    monkeypatch.setattr(bundle.Store, "of", classmethod(refused))
    reference, store = bundle.source(config)
    assert store is None and reference.manifest is None
    assert (reference.state, reference.reason) == (
        "no_release",
        "skill_data_folder_changed",
    )
    # A machine without a release needs no store, so none is looked for.
    (config.home / ".local/bin/harness").unlink()
    assert bundle.source(config)[0].state == "unmanaged"


def test_the_records_of_a_placement_follow_the_tree_it_was_made_from(
    release: Path,
) -> None:
    config = install(REVISION)
    store = bundle.Store.of(config)
    root = store.root("a" * 64)
    # Nothing is published yet, and a checkout is no release.
    assert bundle.records_dir(config, root) == config.skills_dir
    root.mkdir(parents=True)
    assert bundle.records_dir(config, root) == config.skill_release_records_dir
    assert bundle.records_dir(config, release) == config.skills_dir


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
    root = writable(store.root(pin))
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


def test_a_launcher_text_that_goes_back_up_names_no_runtime(release: Path) -> None:
    """Tidied by its letters such a text reads as the runtime's launcher. The system goes elsewhere."""
    config = install(REVISION)
    data = config.data.resolve()
    launcher = config.home / ".local/bin/harness"
    launcher.unlink()
    elsewhere = config.home / "elsewhere"
    (elsewhere / "deep").mkdir(parents=True)
    (elsewhere / "runtime" / ("1" * 40) / "bin").mkdir(parents=True)
    (elsewhere / "runtime" / ("1" * 40) / "bin/harness").touch(mode=0o700)
    (data / "hop").symlink_to(elsewhere / "deep")
    text = f"{data}/hop/../runtime/{'1' * 40}/bin/harness"
    launcher.symlink_to(text)
    assert os.path.normpath(text) == str(data / "runtime" / ("1" * 40) / "bin/harness")
    assert launcher.resolve() == elsewhere / "runtime" / ("1" * 40) / "bin/harness"
    found = installation.installed(config)
    # It does not lead into the runtime, and its text does not name the runtime either.
    assert (found.prefix, found.revision, found.reason) == (
        None,
        None,
        "unmanaged_launcher",
    )


def test_the_data_folder_has_to_be_the_folder_the_system_finds_at_its_path(
    release: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the data folder is, is worked out once. That only proposes where to open it."""
    config = install(REVISION)
    assert installation.installed(config).revision == REVISION
    bundle.Store.of(config)
    # Another folder with a whole installation of another revision in it.
    decoy = config.home / "decoy"
    shutil.copytree(config.data, decoy, symlinks=True)
    (decoy / "runtime" / ("1" * 40) / "release.json").write_text(
        json.dumps({"installed_revision": OTHER})
    )
    launcher = config.home / ".local/bin/harness"
    launcher.unlink()
    launcher.symlink_to(decoy / "runtime" / ("1" * 40) / "bin/harness")
    assert installation.installed(config).reason == "unmanaged_launcher"
    real = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        return decoy if self == config.data else real(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    found = installation.installed(config)
    assert (found.prefix, found.revision, found.reason) == (
        None,
        None,
        "runtime_unreadable",
    )
    with pytest.raises(HarnessError) as refused:
        bundle.Store.of(config)
    assert refused.value.code == "skill_data_folder_changed"
    monkeypatch.undo()

    # A data folder that is not there yet is nothing to tell apart: the first release makes it.
    shutil.rmtree(config.data)
    assert bundle.Store.of(config).releases == config.data / "skill-releases"
